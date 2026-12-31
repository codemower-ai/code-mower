"""Single-process Code Mower audit worker daemon executor (Epic #1386, v2.2.0 control-plane API)."""
from __future__ import annotations

import argparse
import errno
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from . import __version__, audit_publication as publication, file_locks, vendor_families as vendors
from .github_app.audit_dispatch import AUDIT_VERDICT_SCHEMA, SEVERITY_COUNT_KEYS, AuditDispatchError, AuditVerdictPayload, sanitize_duration_seconds, sanitize_severity_counts, sanitize_telemetry_effort, sanitize_telemetry_model
from .github_app.webhook import compute_webhook_signature
from .provider_runners.process import cleanup_ephemeral_audit_home, prepare_ephemeral_audit_home
from .provider_runners.verdict_artifacts import collect_path_roots, normalize_structured_finding

DEFAULT_WORKER_ENV_REL, DEFAULT_MIRRORS_REL = Path(".config/code-mower/worker.env"), Path(".local/share/code-mower/mirrors")
WORKER_TOKEN_ENV_KEY, CONTROL_PLANE_URL_ENV_KEY, SIGNATURE_HEADER, VERDICT_PATH_ENV_KEY = "CODE_MOWER_WORKER_TOKEN", "CODE_MOWER_CONTROL_PLANE_URL", "X-Code-Mower-Signature-256", "CODE_MOWER_WORKER_VERDICT_PATH"
AMBIENT_ANTIGRAVITY_HOME_ENV_KEY, GIT_TOKEN_ENV_KEY = "CODE_MOWER_ALLOW_AMBIENT_ANTIGRAVITY_HOME", "CODE_MOWER_GIT_TOKEN"
_GITHUB_TOKEN_CREDENTIAL_HELPER = "!f() { test \"$1\" = get && printf 'username=x-access-token\\npassword=%s\\n' \"$CODE_MOWER_GIT_TOKEN\"; }; f"
MAX_WORKER_ENV_BYTES, MAX_RESPONSE_BYTES, MAX_ARTIFACT_BYTES = 262_144, 1_048_576, 1_048_576
DEFAULT_CONCURRENCY, MAX_CONCURRENCY, DEFAULT_CLAIM_WAIT_SECONDS, MAX_RETAINED_RESULTS = 4, 16, 25, 100
DEFAULT_HEARTBEAT_INTERVAL_SECONDS, DEFAULT_JOB_TIMEOUT_SECONDS, DEFAULT_KILL_GRACE_SECONDS = 30.0, 900.0, 5.0
DEFAULT_HTTP_TIMEOUT_SECONDS, DEFAULT_GIT_TIMEOUT_SECONDS, DEFAULT_CLONE_TIMEOUT_SECONDS, DEFAULT_LOCK_TIMEOUT_SECONDS = 15.0, 180.0, 600.0, 600.0
CLONE_TIMEOUT_ENV_KEY = "CODE_MOWER_CLONE_TIMEOUT_SECONDS"
_BARE_MIRROR_ENTRY_NAMES = frozenset({".code-mower-mirror", "HEAD", "config", "description", "hooks", "info", "objects", "refs", "packed-refs", "worktrees", "branches", "logs", "shallow", "FETCH_HEAD", "ORIG_HEAD", "commondir", "gc.log", "gc.pid", "packed-refs.new"})
LANE_MODULES: Mapping[str, str] = {"codex": "code_mower.codex_audit_pr", "claude": "code_mower.claude_audit_pr", "antigravity": "code_mower.antigravity_cli_audit_pr"}
DEFAULT_LANES: tuple[str, ...] = ("codex", "claude")
_STRICT_ENV_KEY_RE, _REPO_SLUG_RE, _SHA40_RE = re.compile(r"^[A-Z_][A-Z0-9_]*\Z"), re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z"), re.compile(r"^[0-9a-f]{40}\Z")
_WORKER_ID_RE, _ERROR_CODE_RE, _SUMMARY_PROSE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z"), re.compile(r"^[a-z0-9_]{1,64}\Z"), re.compile(r"[|`]|\b(?:def|class|function) \w+[:(]|\b(?:print|console\.log)\(")
_UNICODE_LINE_SEPS, _LOCALHOST_HOSTS = frozenset("\x85\u2028\u2029"), frozenset({"localhost", "127.0.0.1", "::1"})
_BASE_CHILD_ENV_KEYS = frozenset({"PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "PYTHONPATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})
_LANE_PROVIDER_ENV_KEYS: Mapping[str, frozenset[str]] = {"codex": frozenset({"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT", "CODEX_MODEL", "OPENAI_MODEL", "CODE_MOWER_CODEX_MODEL", "CODEX_CLI_PATH", "GITHUB_TOKEN"}), "claude": frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT", "ANTHROPIC_API_KEY", "CLAUDE_AUDIT_MODEL", "CLAUDE_AUDIT_EFFORT", "CLAUDE_CLI_PATH", "GITHUB_TOKEN"}), "antigravity": frozenset({"CODE_MOWER_ANTIGRAVITY_MODEL", "ANTIGRAVITY_MODEL", "CODE_MOWER_ANTIGRAVITY_EFFORT", "ANTIGRAVITY_CLI_COMMAND", "ANTIGRAVITY_CLI_USE_AMBIENT_HOME", AMBIENT_ANTIGRAVITY_HOME_ENV_KEY, "GITHUB_TOKEN"})}
_LANE_HEALTH_STATES, _LANE_HEALTH_KEY_RE, _MAX_LANE_HEALTH_ENTRIES = frozenset({"healthy", "degraded", "unavailable", "unknown"}), re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}\Z"), 16
_LANE_CLI_SPECS: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "codex": (("CODEX_CLI_PATH",), ("codex",)),
    "claude": (("CLAUDE_CLI_PATH",), ("claude",)),
    "antigravity": (("ANTIGRAVITY_CLI_COMMAND", "ANTIGRAVITY_CLI_PATH"), ("agy", "antigravity")),
    "gemini": (("GEMINI_CLI_COMMAND",), ("gemini",)),
    "grok": (("GROK_BUILD_COMMAND",), ("grok",)),
}
_WORKER_PROBE_CLI_ENV_KEYS = ("CODEX_CLI_PATH", "CLAUDE_CLI_PATH", "ANTIGRAVITY_CLI_COMMAND")
_GIT_UNSET_ENV_KEYS = (WORKER_TOKEN_ENV_KEY, GIT_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR")
_AUDITOR_STRIP_ENV_KEYS = (WORKER_TOKEN_ENV_KEY, GIT_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN")
class WorkerError(RuntimeError): ...
class WorkerControlPlaneError(WorkerError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl): raise WorkerControlPlaneError(f"control-plane unexpected redirect (HTTP {code})", status_code=code)  # type: ignore[override]  # noqa: E704
@dataclass(frozen=True)
class JobResult:
    status: str; repo: str; pr_number: int; head_sha: str; lane: str; verdict: str | None = None; error_code: str | None = None  # noqa: E702
def _req(cond: object, msg: str, val: Any = None, err: type[WorkerError] = WorkerError) -> Any:
    if not cond: raise err(msg)  # noqa: E701
    return val
@contextmanager
def _guard(msg: str, *excs: type[BaseException], err: type[WorkerError] = WorkerError) -> Iterator[None]:
    try: yield  # noqa: E701
    except excs as exc: raise err(msg) from exc  # noqa: E701
def _pos_float(val: Any, name: str) -> float: return float(_req(not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val) and val > 0, f"{name} must be positive finite", val))  # noqa: E704
def validate_repo_slug(repo: str) -> str:
    _req(isinstance(repo, str) and _REPO_SLUG_RE.fullmatch(repo) and ".." not in repo, f"invalid repository slug: {repo!r}")
    owner, name = repo.split("/", 1)
    return _req(owner not in {".", ".."} and name not in {".", ".."} and not owner.startswith("-") and not name.startswith("-"), f"invalid repository slug: {repo!r}", repo)
def validate_head_sha(head_sha: str) -> str: return _req(_SHA40_RE.fullmatch(norm := (head_sha.strip().lower() if isinstance(head_sha, str) else "")), f"invalid head_sha: {head_sha!r}", norm)  # noqa: E704
def validate_pr_number(pr_number: Any) -> int: return _req(type(pr_number) is int and pr_number > 0, f"invalid pr_number: {pr_number!r}", pr_number)  # noqa: E704
def normalize_lane(lane: str) -> str: return _req((canonical := vendors.canonicalize_lane_alias(lane)) in LANE_MODULES, f"unsupported worker lane: {lane!r}", canonical)  # noqa: E704
def _merge_worker_path(path_override: str | None, base_path: str | None) -> str | None:
    if not path_override:
        return base_path
    parts = [*(path_override.split(os.pathsep)), *(str(base_path or "").split(os.pathsep))]
    return os.pathsep.join(dict.fromkeys(p for p in parts if p and os.path.isabs(p) and not any(ord(c) < 32 or ord(c) == 127 for c in p)))
def _sanitize_search_path(raw_path: str | None) -> str:
    if not isinstance(raw_path, str) or not raw_path:
        return ""
    return os.pathsep.join(dict.fromkeys(p for p in raw_path.split(os.pathsep) if p and os.path.isabs(p) and not any(ord(c) < 32 or ord(c) == 127 for c in p)))
def _normalize_cli_override(raw: str) -> str | None:
    if not raw or raw != raw.strip() or raw in {".", ".."} or raw.startswith("~") or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return None
    has_sep = (os.sep in raw) or (os.altsep is not None and os.altsep in raw)
    return None if has_sep and not os.path.isabs(raw) else raw
def _resolve_lane_cli_spec(norm_lane: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    if spec := _LANE_CLI_SPECS.get(norm_lane):
        return spec
    preflight_vendor = vendors.resolve_preflight_vendor(norm_lane)
    if preflight_vendor is not None and preflight_vendor[0] == "grok-build":
        return _LANE_CLI_SPECS["grok"]
    return _LANE_CLI_SPECS.get(vendors.canonicalize_lane_alias(norm_lane))
def _probe_candidates_executable(candidates: Sequence[str], *, search_path: str | None, which: Callable[..., str | None]) -> bool:
    for cmd in candidates:
        try:
            found = which(cmd, path=search_path) if which is shutil.which else which(cmd)
        except (OSError, ValueError):
            continue
        if isinstance(found, str) and bool(found.strip()):
            return True
    return False
def _build_probe_env(worker_env: Mapping[str, str], *, ambient_env: Mapping[str, str] | None = None) -> dict[str, str]:
    src = os.environ if ambient_env is None else ambient_env
    out: dict[str, str] = {}
    merged_path = _merge_worker_path(worker_env.get("PATH"), src.get("PATH"))
    if merged_path is not None:
        out["PATH"] = merged_path
    if pathext := src.get("PATHEXT"):
        out["PATHEXT"] = pathext
    for key in _WORKER_PROBE_CLI_ENV_KEYS:
        if isinstance(val := worker_env.get(key), str) and val:
            out[key] = val
    return out
def _safe_probe_lane_health(lanes: Sequence[str], worker_env: Mapping[str, str]) -> dict[str, str] | None:
    try:
        return probe_worker_lane_health(lanes, env=_build_probe_env(worker_env))
    except Exception:
        return None
def _validate_lane_health_map(lane_health: Mapping[str, str]) -> dict[str, str]:
    _req(isinstance(lane_health, Mapping) and len(lane_health) <= _MAX_LANE_HEALTH_ENTRIES, "invalid lane_health")
    out: dict[str, str] = {}
    for raw_lane, raw_status in lane_health.items():
        _req(isinstance(raw_lane, str) and isinstance(raw_status, str), "invalid lane_health entry")
        lane, status = raw_lane.strip().lower(), raw_status.strip().lower()
        _req(_LANE_HEALTH_KEY_RE.fullmatch(lane) is not None and status in _LANE_HEALTH_STATES, "invalid lane_health entry")
        out[lane] = status
    return out
def probe_worker_lane_health(lanes: Sequence[str], *, env: Mapping[str, str] | None = None, which: Callable[..., str | None] | None = None) -> dict[str, str]:
    """Probe local CLI binary availability for configured lanes without running LLM calls or leaking host paths."""
    _req(isinstance(lanes, Sequence) and not isinstance(lanes, (str, bytes)), "lanes must be a sequence of lane names")
    src_env = os.environ if env is None else env
    raw_path = src_env.get("PATH")
    search_path = _sanitize_search_path(os.defpath if raw_path is None else raw_path)
    resolver = shutil.which if which is None else which
    health: dict[str, str] = {}
    for raw_lane in lanes:
        if not isinstance(raw_lane, str):
            continue
        norm_lane = raw_lane.strip().lower()
        if not norm_lane or _LANE_HEALTH_KEY_RE.fullmatch(norm_lane) is None or norm_lane in health:
            continue
        if len(health) >= _MAX_LANE_HEALTH_ENTRIES:
            break
        spec = _resolve_lane_cli_spec(norm_lane)
        if spec is None:
            health[norm_lane] = "unknown"
            continue
        env_vars, binaries = spec
        override = next((val for var in env_vars if isinstance(val := src_env.get(var), str) and val), None)
        if override is not None:
            normalized = _normalize_cli_override(override)
            if normalized is None:
                health[norm_lane] = "unavailable"
                continue
            candidates: Sequence[str] = binaries if normalized == binaries[0] else (normalized,)
        else:
            candidates = binaries
        health[norm_lane] = "healthy" if _probe_candidates_executable(candidates, search_path=search_path, which=resolver) else "unavailable"
    return health
def allow_ambient_antigravity_home(env: Mapping[str, str] | None = None) -> bool:
    raw = (os.environ if env is None else env).get(AMBIENT_ANTIGRAVITY_HOME_ENV_KEY)
    return isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes", "on"}
def validate_worker_id(raw: str) -> str: return _req((c := raw.strip() if isinstance(raw, str) else "") and _WORKER_ID_RE.fullmatch(c) and ".." not in c, f"invalid worker_id: {raw!r}", c)  # noqa: E704
def default_worker_id(*, host: str | None = None, install_root: str | Path | None = None, env_file: str | Path | None = None, home: Path | None = None, env: Mapping[str, str] | None = None) -> str:
    """Return a deterministic per-host+install worker_id that stays stable across restarts."""
    raw_host = socket.gethostname() if host is None else str(host)
    sanitized = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "-", raw_host)).strip("._-")
    prefix = (sanitized or "worker")[:96].rstrip("._-") or "worker"
    if install_root is not None: root_path = Path(install_root).expanduser()  # noqa: E701
    elif env_file is not None: root_path = Path(env_file).expanduser()  # noqa: E701
    else: root_path = _resolve_state_home(home, env) / DEFAULT_WORKER_ENV_REL  # noqa: E701
    norm_root = os.path.realpath(os.path.abspath(str(root_path)))
    suffix = hashlib.sha256(norm_root.encode("utf-8")).hexdigest()[:8]
    return validate_worker_id(f"{prefix}-{suffix}")
def _validate_secret_token(raw: str, label: str) -> str: return _req(isinstance(raw, str) and raw and not any(ord(c) <= 32 or ord(c) >= 127 for c in raw), f"{label} must be a non-empty printable ASCII token without whitespace", raw)  # noqa: E704
def _redact_secret(text: str, *secrets_to_scrub: str | None) -> str:
    redacted = text
    for secret in secrets_to_scrub:
        if isinstance(secret, str) and secret:
            redacted = redacted.replace(secret, "[REDACTED]")
            encoded = urlparse.quote(secret, safe="")
            if encoded and encoded != secret:
                redacted = redacted.replace(encoded, "[REDACTED]")
    return redacted
def _redact_process_stream(val: Any, *secrets_to_scrub: str | None) -> Any:
    if val is None: return None  # noqa: E701
    if isinstance(val, bytes): return _redact_secret(val.decode("utf-8", errors="replace"), *secrets_to_scrub).encode("utf-8")  # noqa: E701
    return _redact_secret(str(val), *secrets_to_scrub)
def _read_strict_file_bytes(path: Path, *, label: str, max_bytes: int, require_0600: bool) -> bytes:
    _req(not path.is_symlink(), f"refusing symlink for {label}: {path}")
    try: fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))  # noqa: E701
    except OSError as exc: raise WorkerError(f"refusing symlink for {label}: {path}" if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)} else f"cannot open {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    try:
        with _guard(f"cannot read {label} {path}", OSError):
            fst = os.fstat(fd)
            _req(stat.S_ISREG(fst.st_mode) and fst.st_size <= max_bytes, f"{label} is not a regular file or exceeds {max_bytes} bytes")
            if require_0600 and os.name == "posix":
                euid, mode = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()), stat.S_IMODE(fst.st_mode)
                _req(fst.st_uid == euid and (mode & 0o077) == 0 and mode in {0o600, 0o400}, f"{label} has unsafe owner/mode {mode:04o} (expected 0600/0400); run: chmod 600 {shlex.quote(str(path))}")
            with os.fdopen(fd, "rb") as handle: fd, raw = -1, handle.read(max_bytes + 1)  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
    return _req(len(raw) <= max_bytes, f"{label} exceeds maximum size ({max_bytes} bytes)", raw)
def load_worker_env(path: str | Path | None = None, *, env: Mapping[str, str] | None = None, require_token: bool = True) -> dict[str, str]:
    """Strictly load ~/.config/code-mower/worker.env (mode 0600/0400, no symlinks, no shell eval)."""
    explicit, parsed = path is not None, {}
    target = Path(path).expanduser() if explicit else Path.home() / DEFAULT_WORKER_ENV_REL
    if explicit or os.path.lexists(target):
        raw = _read_strict_file_bytes(target, label="worker.env", max_bytes=MAX_WORKER_ENV_BYTES, require_0600=True)
        _req(b"\x00" not in raw and b"\r" not in raw, "worker.env contains forbidden NUL or CR character")
        with _guard("worker.env is not valid UTF-8", UnicodeDecodeError): text = raw.decode("utf-8")  # noqa: E701
        for lineno, line in enumerate(text.split("\n"), start=1):
            _req(not any(c in _UNICODE_LINE_SEPS for c in line), f"worker.env:{lineno}: forbidden multiline separator")
            if not (stripped := line.strip()) or stripped.startswith("#"): continue  # noqa: E701
            key, raw_val = _req("=" in line, f"worker.env:{lineno}: malformed line (missing '=')", line).split("=", 1)
            _req(_STRICT_ENV_KEY_RE.fullmatch(key) and key not in parsed and not any(ord(c) < 32 or ord(c) == 127 for c in raw_val), f"worker.env:{lineno}: invalid, duplicate, or control-char env entry")
            q = raw_val[0] if raw_val.startswith(('"', "'")) else ""
            parsed[key] = _req(len(raw_val) >= 2 and raw_val[-1] == q and q not in raw_val[1:-1] and not (q == '"' and "\\" in raw_val[1:-1]), f"worker.env:{lineno}: malformed quotes in {key}", raw_val[1:-1]) if q else _req(not raw_val.endswith(('"', "'")), f"worker.env:{lineno}: unbalanced trailing quote in {key}", raw_val)
    if WORKER_TOKEN_ENV_KEY not in parsed and (fallback := str((os.environ if env is None else env).get(WORKER_TOKEN_ENV_KEY, "")).strip()): parsed[WORKER_TOKEN_ENV_KEY] = fallback  # noqa: E701
    if require_token: _validate_secret_token(_req(parsed.get(WORKER_TOKEN_ENV_KEY), f"missing required {WORKER_TOKEN_ENV_KEY} in {target} or environment", parsed.get(WORKER_TOKEN_ENV_KEY)), WORKER_TOKEN_ENV_KEY)  # noqa: E701
    return parsed
def _validate_control_plane_url(base_url: str, *, allow_insecure_localhost: bool) -> str:
    raw = _req((s := base_url.strip() if isinstance(base_url, str) else "") and "\\" not in s and not any(ord(c) <= 32 or ord(c) >= 127 for c in s), "control-plane URL must be a valid non-empty URL", base_url.strip() if isinstance(base_url, str) else "")
    parsed = urlparse.urlsplit(raw)
    with _guard("control-plane URL has invalid port", ValueError): port = parsed.port  # noqa: E701
    _req(parsed.username is None and parsed.password is None and not parsed.query and not parsed.fragment and parsed.hostname and port != 0 and not parsed.netloc.endswith(":") and ".." not in parsed.path.split("/"), "control-plane URL must not include credentials, query, fragment, or invalid path/port")
    return _req(parsed.scheme == "https" or (parsed.scheme == "http" and allow_insecure_localhost and parsed.hostname.lower() in _LOCALHOST_HOSTS), "control-plane URL must use https:// (or http://localhost with allow_insecure_localhost=True)", raw.rstrip("/"))
class WorkerControlPlaneClient:
    """HMAC-SHA256 authenticated HTTPS client for the v2.2.0 worker control plane."""
    def __init__(self, base_url: str, token: str, *, allow_insecure_localhost: bool = False, timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS, user_agent: str = f"code-mower-worker/{__version__}") -> None:
        self.base_url, self._token = _validate_control_plane_url(base_url, allow_insecure_localhost=allow_insecure_localhost), _validate_secret_token(token, WORKER_TOKEN_ENV_KEY)
        self._timeout, self._user_agent, self._opener = _pos_float(timeout_seconds, "timeout_seconds"), user_agent, urlrequest.build_opener(_NoRedirectHandler())
        self._lane_health_backoff_until = 0.0
    def _post_json(self, endpoint: str, payload: Mapping[str, Any], *, timeout: float | None = None) -> dict[str, Any] | None:
        raw_body = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        req = urlrequest.Request(f"{self.base_url}{endpoint}", data=raw_body, method="POST", headers={"Authorization": f"Bearer {self._token}", SIGNATURE_HEADER: compute_webhook_signature(raw_body, self._token), "Content-Type": "application/json", "Accept": "application/json", "User-Agent": self._user_agent})
        try:
            with self._opener.open(req, timeout=self._timeout if timeout is None else timeout) as resp:
                raw_resp = b"" if getattr(resp, "status", 200) == 204 else resp.read(MAX_RESPONSE_BYTES + 1)
        except urlerror.HTTPError as exc:
            with suppress(Exception): exc.close()  # noqa: E701
            raise WorkerControlPlaneError(f"control-plane POST {endpoint} failed with HTTP {exc.code}", status_code=exc.code) from None
        except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc: raise WorkerControlPlaneError(f"control-plane POST {endpoint} failed: {type(exc).__name__}") from None  # noqa: E701
        _req(len(raw_resp) <= MAX_RESPONSE_BYTES, f"control-plane POST {endpoint} response exceeded {MAX_RESPONSE_BYTES} bytes", err=WorkerControlPlaneError)
        with _guard(f"control-plane POST {endpoint} returned invalid JSON", UnicodeDecodeError, json.JSONDecodeError, err=WorkerControlPlaneError): parsed = json.loads(raw_resp.decode("utf-8")) if raw_resp.strip() else None  # noqa: E701
        return None if parsed is None else _req(isinstance(parsed, dict), f"control-plane POST {endpoint} returned non-object JSON", parsed, WorkerControlPlaneError)
    def _post_with_optional_lane_health(self, endpoint: str, body: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any] | None:
        if "lane_health" in body and time.monotonic() < self._lane_health_backoff_until:
            return self._post_json(endpoint, {k: v for k, v in body.items() if k != "lane_health"}, timeout=timeout)
        try:
            return self._post_json(endpoint, body, timeout=timeout)
        except WorkerControlPlaneError as exc:
            if exc.status_code == 400 and "lane_health" in body:
                resp = self._post_json(endpoint, {k: v for k, v in body.items() if k != "lane_health"}, timeout=timeout)
                self._lane_health_backoff_until = time.monotonic() + 300.0
                return resp
            raise
    def claim(self, worker_id: str, lanes: Sequence[str], *, version: str, host: str, active_jobs: int, wait_seconds: int = DEFAULT_CLAIM_WAIT_SECONDS, lane_health: Mapping[str, str] | None = None) -> dict[str, Any] | None:
        body: dict[str, Any] = {"worker_id": worker_id, "lanes": list(lanes), "version": version, "host": host, "active_jobs": active_jobs, "wait_seconds": wait_seconds}
        if lane_health is not None:
            body["lane_health"] = _validate_lane_health_map(lane_health)
        resp = self._post_with_optional_lane_health("/worker/claim", body, timeout=max(self._timeout, float(wait_seconds) + 10.0))
        return None if not resp else ((dict(resp["job"]) if isinstance(resp["job"], Mapping) else None) if "job" in resp else (resp if {"repo", "head_sha"} <= resp.keys() else None))
    def heartbeat(self, lease_token: str, worker_id: str, *, version: str, host: str, active_jobs: int, lanes: Sequence[str] | None = None, lane_health: Mapping[str, str] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"lease_token": lease_token, "worker_id": worker_id, "version": version, "host": host, "active_jobs": active_jobs}
        if lanes is not None:
            body["lanes"] = list(lanes)
        if lane_health is not None:
            body["lane_health"] = _validate_lane_health_map(lane_health)
        return self._post_with_optional_lane_health("/worker/heartbeat", body) or {"ok": True, "cancelled": False}
    def submit_verdict(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._post_json("/audit-verdicts", payload) or {"ok": True}  # noqa: E704
def _github_git_env(*, github_https: bool = False, github_token: str | None = None, gh_config_dir: str | None = None, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {**{k: v for k, v in (os.environ if base_env is None else base_env).items() if k not in _GIT_UNSET_ENV_KEYS and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}, "GIT_TERMINAL_PROMPT": "0"}
    if github_https:
        cleaned_tok = github_token.strip() if isinstance(github_token, str) else ""
        if cleaned_tok:
            tok = _validate_secret_token(cleaned_tok, "github_token")
            env.update({"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": "", "GIT_CONFIG_KEY_2": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_2": _GITHUB_TOKEN_CREDENTIAL_HELPER, GIT_TOKEN_ENV_KEY: tok})
        else:
            env.update({"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_1": "", "GIT_CONFIG_KEY_2": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_2": "!gh auth git-credential"})
            if gh_config_dir: env["GH_CONFIG_DIR"] = gh_config_dir  # noqa: E701
    return env
def _resolve_clone_timeout(clone_timeout_seconds: float | None = None, *, env: Mapping[str, str] | None = None) -> float:
    if clone_timeout_seconds is not None:
        return _pos_float(clone_timeout_seconds, "clone_timeout_seconds")
    raw = (os.environ if env is None else env).get(CLONE_TIMEOUT_ENV_KEY)
    if raw is None or not str(raw).strip():
        return DEFAULT_CLONE_TIMEOUT_SECONDS
    with _guard(f"{CLONE_TIMEOUT_ENV_KEY} must be positive finite", ValueError, TypeError):
        parsed = float(str(raw).strip())
    return _pos_float(parsed, CLONE_TIMEOUT_ENV_KEY)
class BareMirrorManager:
    """Thread/process-safe local bare git mirror cache with ephemeral detached worktrees."""
    def __init__(self, mirrors_dir: str | Path | None = None, *, url_builder: Callable[[str], str] | None = None, git_timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS, clone_timeout_seconds: float | None = None, lock_timeout_seconds: float | None = None, github_token: str | None = None) -> None:
        self.mirrors_dir = Path(mirrors_dir).expanduser() if mirrors_dir is not None else Path.home() / DEFAULT_MIRRORS_REL
        self._url_builder, self._github_token = url_builder, github_token
        self._git_timeout = _pos_float(git_timeout_seconds, "git_timeout_seconds")
        self._clone_timeout = _resolve_clone_timeout(clone_timeout_seconds)
        self._lock_timeout = max(DEFAULT_LOCK_TIMEOUT_SECONDS, self._clone_timeout) if lock_timeout_seconds is None else _pos_float(lock_timeout_seconds, "lock_timeout_seconds")
    def mirror_path(self, repo: str) -> Path:
        owner, name = validate_repo_slug(repo).split("/", 1)
        return self.mirrors_dir / f"{owner}__{name}.git"
    def _git_env(self, *, github_https: bool = False, github_token: str | None = None) -> dict[str, str]: return _github_git_env(github_https=github_https, github_token=github_token or self._github_token)  # noqa: E704
    def _run_git(self, args: Sequence[str], *, check: bool = True, timeout: float | None = None, max_timeout: float | None = None, github_https: bool = False, github_token: str | None = None) -> subprocess.CompletedProcess[str]:
        eff_tok = github_token or self._github_token
        cap = self._git_timeout if max_timeout is None else max_timeout
        eff_timeout = cap if timeout is None else min(cap, _req(timeout > 0, "checkout timed out", timeout))
        try:
            proc = subprocess.run(["git", "-c", "protocol.ext.allow=never", *args], shell=False, capture_output=True, text=True, check=False, timeout=eff_timeout, env=self._git_env(github_https=github_https, github_token=github_token), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkerError(_redact_secret(f"git command failed: {type(exc).__name__}", eff_tok)) from None
        return _req(not check or proc.returncode == 0, _redact_secret(f"git exited with code {proc.returncode}", eff_tok), proc)
    def _remove_mirror_dir(self, target: Path) -> None:
        if not os.path.lexists(target):
            return
        _req(not self.mirrors_dir.is_symlink(), "refusing symlinked mirrors dir")
        _req(not target.is_symlink(), f"refusing symlinked mirror path: {target}")
        mirrors_root = self.mirrors_dir.resolve()
        _req(
            target.name not in {"", ".", ".."}
            and target.parent.resolve() == mirrors_root
            and target.resolve().parent == mirrors_root
            and target.resolve() != mirrors_root,
            f"refusing mirror cleanup outside mirrors_dir: {target}",
        )
        _req(target.is_dir(), f"mirror path is not a directory: {target}")
        shutil.rmtree(target)
    def _is_removable_bare_mirror(self, mirror: Path, *, rem_fn: Callable[[], float | None]) -> bool:
        if mirror.is_symlink() or not mirror.is_dir():
            return False
        try:
            entries = list(mirror.iterdir())
        except OSError:
            return False
        if not entries or not all(not e.is_symlink() and (e.name in _BARE_MIRROR_ENTRY_NAMES or e.name.endswith(".lock")) for e in entries):
            return False
        head, marker, cfg = mirror / "HEAD", mirror / ".code-mower-mirror", mirror / "config"
        if marker.is_file() and not marker.is_symlink():
            return True
        if head.is_symlink() or not head.is_file() or cfg.is_symlink() or not cfg.is_file():
            return False
        bare_cfg = self._run_git(["config", "--file", str(cfg), "--bool", "--get", "core.bare"], check=False, timeout=rem_fn())
        return bare_cfg.returncode == 0 and bare_cfg.stdout.strip().lower() == "true"
    @staticmethod
    def _has_active_worktrees(mirror: Path) -> bool:
        wt_admin = mirror / "worktrees"
        if wt_admin.is_symlink() or not wt_admin.is_dir():
            return False
        with suppress(OSError):
            return any(True for _ in wt_admin.iterdir())
        return True
    def _safe_remove_corrupt_mirror(self, mirror: Path, *, rem_fn: Callable[[], float | None]) -> None:
        self._run_git(["--git-dir", str(mirror), "worktree", "prune"], check=False, timeout=rem_fn())
        _req(not self._has_active_worktrees(mirror), "refusing to remove mirror with active worktrees")
        _req(self._is_removable_bare_mirror(mirror, rem_fn=rem_fn), f"refusing to remove non-mirror directory: {mirror}")
        self._remove_mirror_dir(mirror)
    def _cleanup_stale_clone_dirs(self, owner: str, name: str) -> None:
        pattern = re.compile(re.escape(f".{owner}__{name}.clone-") + r"[0-9a-f]{16}\Z")
        with suppress(OSError):
            for entry in self.mirrors_dir.iterdir():
                if pattern.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
                    with suppress(OSError, WorkerError):
                        self._remove_mirror_dir(entry)
    def _is_valid_bare_mirror(self, mirror: Path, *, rem_fn: Callable[[], float | None]) -> bool:
        if mirror.is_symlink() or not mirror.is_dir():
            return False
        head, objects, refs, config = mirror / "HEAD", mirror / "objects", mirror / "refs", mirror / "config"
        if (
            head.is_symlink() or not head.is_file()
            or objects.is_symlink() or not objects.is_dir()
            or refs.is_symlink() or not refs.is_dir()
            or config.is_symlink() or not config.is_file()
        ):
            return False
        git_m = ["--git-dir", str(mirror)]
        bare = self._run_git([*git_m, "rev-parse", "--is-bare-repository"], check=False, timeout=rem_fn())
        if bare.returncode != 0 or bare.stdout.strip() != "true":
            return False
        remote = self._run_git([*git_m, "config", "--get", "remote.origin.url"], check=False, timeout=rem_fn())
        if remote.returncode != 0 or not remote.stdout.strip():
            return False
        tip = self._run_git([*git_m, "rev-list", "-n", "1", "--all"], check=False, timeout=rem_fn())
        return tip.returncode == 0 and bool(_SHA40_RE.fullmatch(tip.stdout.strip().lower()))
    def _clone_bare_mirror(self, remote_url: str, *, mirror: Path, owner: str, name: str, rem_fn: Callable[[], float | None], github_https: bool, github_token: str | None) -> None:
        tmp_parent: Path | None = None
        with _guard("cannot prepare temporary bare mirror directory", OSError):
            for _ in range(8):
                cand = self.mirrors_dir / f".{owner}__{name}.clone-{os.urandom(8).hex()}"
                try:
                    os.mkdir(cand, 0o700)
                    os.chmod(cand, 0o700)
                    tmp_parent = cand
                    break
                except FileExistsError:
                    continue
        _req(tmp_parent is not None, "cannot allocate temporary bare mirror directory")
        assert tmp_parent is not None
        tmp_mirror = tmp_parent / "mirror.git"
        try:
            self._run_git(["clone", "--bare", "--no-tags", "--", remote_url, str(tmp_mirror)], timeout=rem_fn(), max_timeout=self._clone_timeout, github_https=github_https, github_token=github_token)
            _req(self._is_valid_bare_mirror(tmp_mirror, rem_fn=rem_fn), "cloned bare mirror is invalid or empty")
            with _guard("cannot mark bare mirror", OSError):
                (tmp_mirror / ".code-mower-mirror").write_text("1\n", encoding="utf-8")
            _req(not mirror.is_symlink() and not os.path.lexists(mirror), "mirror path appeared unexpectedly during clone")
            with _guard("cannot promote bare mirror", OSError):
                os.replace(tmp_mirror, mirror)
        finally:
            with suppress(OSError, WorkerError):
                self._remove_mirror_dir(tmp_parent)
    def _fetch_commit(self, git_m: Sequence[str], *, valid_pr: int, valid_sha: str, rem_fn: Callable[[], float | None], github_https: bool, github_token: str | None) -> bool:
        self._run_git([*git_m, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"], timeout=rem_fn())
        primary_fetch = self._run_git([*git_m, "fetch", "--no-tags", "--prune", "origin"], check=False, timeout=rem_fn(), github_https=github_https, github_token=github_token)
        for refspec in (None, valid_sha, f"+refs/pull/{valid_pr}/head:refs/pull/{valid_pr}/head"):
            if self._run_git([*git_m, "cat-file", "-e", f"{valid_sha}^{{commit}}"], check=False, timeout=rem_fn()).returncode == 0: break  # noqa: E701
            if refspec is not None: self._run_git([*git_m, "fetch", "--no-tags", "origin", refspec], check=False, timeout=rem_fn(), github_https=github_https, github_token=github_token)  # noqa: E701
        return primary_fetch.returncode == 0
    def _prepare_worktree(self, git_m: Sequence[str], *, valid_pr: int, valid_sha: str, worktree_path: Path, rem_fn: Callable[[], float | None], github_https: bool, github_token: str | None) -> tuple[bool, bool]:
        primary_ok = self._fetch_commit(git_m, valid_pr=valid_pr, valid_sha=valid_sha, rem_fn=rem_fn, github_https=github_https, github_token=github_token)
        if self._run_git([*git_m, "cat-file", "-e", f"{valid_sha}^{{commit}}"], check=False, timeout=rem_fn()).returncode != 0:
            return False, primary_ok
        return self._run_git([*git_m, "worktree", "add", "--detach", str(worktree_path), valid_sha], check=False, timeout=rem_fn()).returncode == 0, False
    @contextmanager
    def checkout(self, repo: str, *, pr_number: int, head_sha: str, worktree_root: Path | None = None, timeout_seconds: float | None = None, github_token: str | None = None) -> Iterator[Path]:
        valid_repo, valid_pr, valid_sha = validate_repo_slug(repo), validate_pr_number(pr_number), validate_head_sha(head_sha)
        remote_url = f"https://github.com/{valid_repo}.git" if self._url_builder is None else self._url_builder(valid_repo)
        _req(isinstance(remote_url, str) and remote_url.strip() and not remote_url.startswith("-") and not any(c in remote_url for c in ("\x00", "\r", "\n")) and not self.mirrors_dir.is_symlink(), "invalid mirror remote URL or symlinked mirrors dir")
        deadline, gh_https = ((time.monotonic() + timeout_seconds) if timeout_seconds is not None else None), remote_url.startswith("https://github.com/")
        def _rem() -> float | None: return None if deadline is None else _req((r := deadline - time.monotonic()) > 0, "checkout timed out", r)  # noqa: E704
        with _guard("cannot prepare mirror/worktree directory", OSError):
            self.mirrors_dir.mkdir(mode=0o700, parents=True, exist_ok=True); wt_container = Path(tempfile.mkdtemp(prefix="cm-wt-", dir=str(worktree_root) if worktree_root else None)); os.chmod(wt_container, 0o700)  # noqa: E702
        mirror, (owner, name) = self.mirror_path(valid_repo), valid_repo.split("/", 1)
        lock_path, worktree_path, added_worktree, git_m = self.mirrors_dir / f".{owner}__{name}.lock", wt_container / "repo", False, ["--git-dir", str(mirror)]
        try:
            _req(not mirror.is_symlink() and not lock_path.is_symlink(), "refusing symlinked mirror or lock path")
            lock_wait = min(self._lock_timeout, rem) if (rem := _rem()) is not None else self._lock_timeout
            with _guard("mirror lock failed", file_locks.FileLockError, OSError), file_locks.exclusive_file_lock(lock_path, timeout_seconds=lock_wait):
                self._cleanup_stale_clone_dirs(owner, name)
                reused_existing = False
                if os.path.lexists(mirror):
                    _req(not mirror.is_symlink() and mirror.is_dir(), f"mirror path is not a directory: {mirror}")
                    if self._is_valid_bare_mirror(mirror, rem_fn=_rem):
                        reused_existing = True
                    else:
                        self._safe_remove_corrupt_mirror(mirror, rem_fn=_rem)
                if not os.path.lexists(mirror):
                    self._clone_bare_mirror(remote_url, mirror=mirror, owner=owner, name=name, rem_fn=_rem, github_https=gh_https, github_token=github_token)
                _req(not mirror.is_symlink() and mirror.is_dir(), f"mirror path is not a directory: {mirror}")
                ok, primary_fetch_ok = self._prepare_worktree(git_m, valid_pr=valid_pr, valid_sha=valid_sha, worktree_path=worktree_path, rem_fn=_rem, github_https=gh_https, github_token=github_token)
                if not ok:
                    should_recover = reused_existing and (
                        not primary_fetch_ok
                        and self._run_git([*git_m, "fsck", "--no-dangling", "--no-progress"], check=False, timeout=_rem()).returncode != 0
                    )
                    if not should_recover:
                        raise WorkerError("git checkout failed")
                    shutil.rmtree(worktree_path, ignore_errors=True)
                    self._safe_remove_corrupt_mirror(mirror, rem_fn=_rem)
                    self._clone_bare_mirror(remote_url, mirror=mirror, owner=owner, name=name, rem_fn=_rem, github_https=gh_https, github_token=github_token)
                    ok_retry, _ = self._prepare_worktree(git_m, valid_pr=valid_pr, valid_sha=valid_sha, worktree_path=worktree_path, rem_fn=_rem, github_https=gh_https, github_token=github_token)
                    _req(ok_retry, "git checkout failed after mirror recovery")
                added_worktree = True
            _req(self._run_git(["-C", str(worktree_path), "rev-parse", "HEAD"], timeout=_rem()).stdout.strip().lower() == valid_sha, "checked-out worktree HEAD mismatch")
            yield worktree_path
        finally:
            if added_worktree and mirror.is_dir() and not mirror.is_symlink():
                with suppress(Exception), file_locks.exclusive_file_lock(lock_path, timeout_seconds=30.0):
                    self._run_git([*git_m, "worktree", "remove", "--force", str(worktree_path)], check=False); self._run_git([*git_m, "worktree", "prune"], check=False)  # noqa: E702
            with suppress(OSError): cleanup_ephemeral_audit_home(wt_container)  # noqa: E701
            shutil.rmtree(wt_container, ignore_errors=True)
def build_auditor_argv(lane: str, *, repo: str, pr_number: int, head_sha: str, worktree_path: Path, artifact_dir: Path, github_token_stdin: bool = False) -> list[str]:
    return [sys.executable, "-P", "-m", "code_mower.worker", "--exec-lane", normalize_lane(lane), "--repo", repo, "--pr", str(pr_number), "--head-sha", head_sha, "--repo-path", str(worktree_path), "--verdict-out", str(artifact_dir / "verdict.json"), *(["--github-token-stdin"] if github_token_stdin else [])]
def build_auditor_env(lane: str, *, home_env: Mapping[str, str], artifact_dir: Path, worker_env: Mapping[str, str], ambient_env: Mapping[str, str] | None = None, source_home: Path | None = None, has_github_token: bool = False) -> dict[str, str]:
    canonical, src = normalize_lane(lane), (os.environ if ambient_env is None else ambient_env)
    child = {**{k: v for k in _BASE_CHILD_ENV_KEYS if (v := src.get(k))}, **home_env, **{k: v for k in _LANE_PROVIDER_ENV_KEYS[canonical] if (v := worker_env.get(k)) or (k == "CLAUDE_AUDIT_EFFORT" and v == "")}, "CODE_MOWER_VERDICT_ARTIFACT_DIR": str(artifact_dir), VERDICT_PATH_ENV_KEY: str(artifact_dir / "verdict.json")}
    if path_override := worker_env.get("PATH"):
        child["PATH"] = _merge_worker_path(path_override, child.get("PATH")) or ""
    if not has_github_token and not (worker_env.get("GITHUB_TOKEN") or worker_env.get("GH_TOKEN") or src.get("GITHUB_TOKEN") or src.get("GH_TOKEN")):
        if gh_cfg := (src.get("GH_CONFIG_DIR") or (str(p) if (p := (source_home or Path.home()) / ".config/gh").is_dir() else "")): child["GH_CONFIG_DIR"] = gh_cfg  # noqa: E701
    for secret_key in _AUDITOR_STRIP_ENV_KEYS: child.pop(secret_key, None)  # noqa: E701
    return child
def _sanitize_summary(raw: Any, *, lane: str, verdict: str, findings_count: int | None) -> str:
    fallback = f"{lane} audit {verdict}" if findings_count is None else f"{lane} audit {verdict} ({findings_count} {'finding' if findings_count == 1 else 'findings'})"
    cleaned = re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7e]+", " ", raw)).strip()[:240].strip() if isinstance(raw, str) else ""
    return fallback if (not cleaned or _SUMMARY_PROSE_RE.search(cleaned) or any(p.search(cleaned) for p in publication.SECRET_OR_DENYLIST_PATTERNS) or publication.contains_unsafe_finding_text(cleaned)) else cleaned
_UNSAFE_APOSTROPHE_RE = re.compile(r"(?<![A-Za-z])'|'(?!(?:s|t|re|ve|ll|d|m)(?![A-Za-z0-9_']))", re.IGNORECASE)
def _has_unsafe_delim(text: str) -> bool:
    return not text.isascii() or '"' in text or "`" in text or bool(_UNSAFE_APOSTROPHE_RE.search(text))
def _sanitize_fix_hint(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or _has_unsafe_delim(raw) or any(p.search(raw) for p in publication.SECRET_OR_DENYLIST_PATTERNS): return None  # noqa: E701
    cleaned = publication.sanitize_finding_title(raw)
    return None if (cleaned == publication.REDACTED_TITLE or publication.REDACTED_VALUE in cleaned or publication.REDACTED_PATH in cleaned or _has_unsafe_delim(cleaned) or _SUMMARY_PROSE_RE.search(cleaned)) else cleaned
_FINDING_ID_LANES: Mapping[str, str] = {"antigravity": "antigravity-cli"}
_LANE_MODEL_ENV_KEYS: Mapping[str, tuple[str, ...]] = {"codex": ("CODE_MOWER_CODEX_MODEL", "CODEX_MODEL", "OPENAI_MODEL"), "claude": ("CLAUDE_AUDIT_MODEL",), "antigravity": ("CODE_MOWER_ANTIGRAVITY_MODEL", "ANTIGRAVITY_MODEL")}
_LANE_EFFORT_ENV_KEYS: Mapping[str, tuple[str, ...]] = {"claude": ("CLAUDE_AUDIT_EFFORT",), "antigravity": ("CODE_MOWER_ANTIGRAVITY_EFFORT",)}
_TELEMETRY_ARTIFACT_KEYS = frozenset({"duration_seconds", "model", "effort", "severity_counts"})
def _count_severities(items: Sequence[Any] | None) -> dict[str, int]:
    counts = {key: 0 for key in SEVERITY_COUNT_KEYS}
    for item in items or ():
        if isinstance(item, Mapping) and (sev := str(item.get("severity") or "").strip().upper()) in counts: counts[sev] += 1  # noqa: E701
    return counts
def _artifact_telemetry(*, raw_findings: Sequence[Any], duration_s: float | None, model: str | None, effort: str | None) -> dict[str, Any]:
    return {"severity_counts": _count_severities(raw_findings), **({"duration_seconds": duration_s} if duration_s is not None else {}), **({"model": model} if model is not None else {}), **({"effort": effort} if effort is not None else {})}
def _digest_artifact_payload(data: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in data.items() if k not in _TELEMETRY_ARTIFACT_KEYS and k != "digest"}
    if isinstance(cleaned.get("verdict"), Mapping):
        cleaned["verdict"] = {k: v for k, v in cleaned["verdict"].items() if k not in _TELEMETRY_ARTIFACT_KEYS}
    return cleaned
def _resolve_lane_env(keys_map: Mapping[str, tuple[str, ...]], sanitize_fn: Callable[[Any], str | None], lane: str, env: Mapping[str, str]) -> str | None:
    return next((val for key in keys_map.get(lane, ()) if (val := sanitize_fn(env.get(key))) is not None), None)
def _extract_verdict_findings(data: Mapping[str, Any], nested: Mapping[str, Any], *, raw_verdict: str, lane: str) -> tuple[list[dict[str, Any]], int, bool, bool, int, dict[str, int]]:
    raw_findings = nested.get("findings") if isinstance(nested.get("findings"), list) else (data.get("findings") if isinstance(data.get("findings"), list) else None)
    id_lane = _FINDING_ID_LANES.get(lane, lane)
    norm_raw = [normalize_structured_finding(it, lane=id_lane) if isinstance(it, dict) else it for it in raw_findings] if raw_findings is not None else None
    raw_body, legacy_total = data.get("comment_body") or nested.get("comment_body"), 0
    norm_titles = lambda items: [{**it, "title": publication.REDACTED_TITLE if _has_unsafe_delim(it["title"]) else it["title"]} if isinstance(it, dict) and isinstance(it.get("title"), str) else it for it in items]  # noqa: E731
    extract_input: dict[str, Any] = {
        "verdict": raw_verdict.upper(),
        "comment_body": raw_body,
        "findings_total": data.get("findings_total", nested.get("findings_total")),
        "findings_truncated": data.get("findings_truncated") is True or nested.get("findings_truncated") is True,
    }
    used_structured = norm_raw is not None and (any(isinstance(it, dict) for it in norm_raw) or raw_verdict.upper() != "BLOCKED")
    source_len = len(raw_findings) if raw_findings is not None else 0
    slice_items: Sequence[Any] = raw_findings if used_structured and raw_findings is not None else ()
    if used_structured:
        extract_input["findings"] = norm_titles(norm_raw)
    elif isinstance(raw_body, str):
        m_items, _ = publication._extract_marker_findings(raw_body)
        if fb_items := (m_items or publication._extract_bullet_findings(raw_body)):
            legacy_total, _ = publication._extract_legacy_comment_totals(raw_body, len(fb_items))
            source_len = max(source_len, len(fb_items))
            slice_items = fb_items
            extract_input["findings"], extract_input["comment_body"], extract_input["findings_truncated"] = norm_titles(fb_items), None, True
    sanitized, total_valid, truncated = publication.extract_sanitized_findings_with_metadata(extract_input, strip_worktree_prefix=True)
    for entry in sanitized:
        if _has_unsafe_delim(entry["title"]): entry["title"] = publication.REDACTED_TITLE  # noqa: E701
    with _guard("invalid_verdict_artifact", publication.Refused, ValueError):
        publication.validate_findings(sanitized)
    raw_count = len(raw_findings) if raw_findings is not None else 0
    total_count = max(total_valid, raw_count, legacy_total)
    truncated = truncated or (len(sanitized) < total_count)
    if norm_raw is not None:
        valid_raw = [it for it in norm_raw if isinstance(it, dict) and str(it.get("severity") or "").strip().upper() in publication.FINDING_SEVERITIES]
        valid_raw.sort(key=lambda it: publication.FINDING_SEVERITY_RANK.get(str(it.get("severity") or "").strip().upper(), 4))
        if len(valid_raw[: publication.MAX_FINDINGS]) == len(sanitized):
            for entry, raw_item in zip(sanitized, valid_raw[: publication.MAX_FINDINGS], strict=True):
                raw_hint = raw_item.get("fix_hint") if isinstance(raw_item.get("fix_hint"), str) and raw_item["fix_hint"].strip() else raw_item.get("recommendation")
                if (hint := _sanitize_fix_hint(raw_hint)) is not None:
                    entry["fix_hint"] = hint
    return sanitized, total_count, truncated, used_structured, source_len, _count_severities(slice_items)
def _parse_verdict_artifact(artifact_dir: Path, *, repo: str, pr_number: int, head_sha: str, lane: str) -> AuditVerdictPayload:
    root_resolved, preferred = artifact_dir.resolve(), artifact_dir / "verdict.json"
    _req(not preferred.is_symlink(), "invalid_verdict_artifact")
    cands = [preferred] if (preferred.exists() and preferred.is_file() and preferred.resolve().is_relative_to(root_resolved)) else sorted((p for p in artifact_dir.rglob("*.json") if not p.is_symlink() and p.is_file() and p.resolve().is_relative_to(root_resolved)), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    with _guard("invalid_verdict_artifact", UnicodeDecodeError, json.JSONDecodeError): data = json.loads(_read_strict_file_bytes(_req(bool(cands), "missing_verdict_artifact", cands[0] if cands else None), label="verdict artifact", max_bytes=MAX_ARTIFACT_BYTES, require_0600=False).decode("utf-8"))  # noqa: E701
    _req(isinstance(data, dict) and data.get("quarantined") is not True and not data.get("quarantine_reason") and data.get("returncode") in (None, 0), "invalid_verdict_artifact")
    a_repo, a_pr, a_sha, a_end, a_lane = data.get("repo"), data.get("pr_number"), data.get("head_sha") or data.get("head_sha_start"), data.get("head_sha_end"), data.get("lane") or data.get("lane_id")
    _req(isinstance(a_repo, str) and a_repo.strip().lower() == repo.lower() and type(a_pr) is int and a_pr == pr_number and isinstance(a_sha, str) and a_sha.strip().lower() == head_sha and (a_end is None or (isinstance(a_end, str) and a_end.strip().lower() == head_sha)) and (a_lane is None or vendors.canonicalize_lane_alias(a_lane) == lane), "invalid_verdict_artifact")
    nested = data["verdict"] if isinstance(data.get("verdict"), Mapping) else data
    raw_verdict = _req((rv := str(nested.get("verdict") or "").strip().lower()) in {"pass", "blocked"}, "inconclusive_verdict", rv)
    diff_truncated = data.get("diff_truncated") is True or nested.get("diff_truncated") is True
    _req(data.get("stale") is not True and not (raw_verdict == "pass" and diff_truncated), "inconclusive_verdict")
    include_findings = data.get("include_structured_findings") is True
    raw_src = nested.get("findings") if isinstance(nested.get("findings"), list) else (data.get("findings") if isinstance(data.get("findings"), list) else None)
    raw_total = data.get("findings_total", nested.get("findings_total"))
    raw_trunc = data.get("findings_truncated") is True or nested.get("findings_truncated") is True
    used_structured = raw_src is not None and (any(isinstance(it, dict) for it in raw_src) or raw_verdict != "blocked")
    source_len = len(raw_src) if raw_src is not None else 0
    legacy_fallback = False
    slice_sev = _count_severities(raw_src if used_structured else ())
    if include_findings:
        sanitized_findings, extracted_count, findings_truncated, used_structured, source_len, slice_sev = _extract_verdict_findings(data, nested, raw_verdict=raw_verdict, lane=lane)
        legacy_fallback = not used_structured and bool(sanitized_findings or source_len)
        findings_truncated = findings_truncated or diff_truncated
        payload_findings: tuple[dict[str, Any], ...] | None = tuple(sanitized_findings)
        raw_len = max(source_len, len(sanitized_findings))
        valid_explicit_total = type(raw_total) is int and 0 <= raw_total <= publication.MAX_FINDING_LINE and raw_total > raw_len and raw_total >= extracted_count
        has_exact_total = (not diff_truncated) and ((not raw_trunc and used_structured) or valid_explicit_total)
        findings_count: int | None = extracted_count if has_exact_total else None
    else:
        raw_findings = raw_src or []
        legacy_total = 0
        if not used_structured and isinstance(raw_body := (data.get("comment_body") or nested.get("comment_body")), str):
            m_items, _ = publication._extract_marker_findings(raw_body)
            if fb_items := (m_items or publication._extract_bullet_findings(raw_body)):
                legacy_total, _ = publication._extract_legacy_comment_totals(raw_body, len(fb_items))
                source_len = max(source_len, len(fb_items))
                slice_sev = _count_severities(fb_items)
                legacy_fallback = True
        if used_structured:
            has_valid_total = (
                type(raw_total) is int
                and 0 <= raw_total <= publication.MAX_FINDING_LINE
                and not diff_truncated
                and (raw_total > len(raw_findings) if raw_trunc else raw_total >= len(raw_findings))
            )
            findings_count = raw_total if has_valid_total else (None if (raw_trunc or diff_truncated) else len(raw_findings))
        elif legacy_fallback or raw_verdict == "blocked":
            min_floor = max(source_len, len(raw_findings))
            has_valid_total = type(raw_total) is int and 0 <= raw_total <= publication.MAX_FINDING_LINE and not diff_truncated and raw_total > min_floor and raw_total >= legacy_total
            findings_count = raw_total if has_valid_total else None
        else:
            has_valid_total = type(raw_total) is int and 0 <= raw_total <= publication.MAX_FINDING_LINE and not diff_truncated and not raw_trunc
            findings_count = raw_total if has_valid_total else (None if (raw_trunc or diff_truncated) else 0)
        payload_findings, findings_truncated = None, False
    raw_digest = data.get("digest")
    digest_hex = raw_digest if isinstance(raw_digest, str) and publication.DIGEST.fullmatch(raw_digest) else publication.digest(publication.canonical(_digest_artifact_payload(data)))
    tel_duration = sanitize_duration_seconds(data["duration_seconds"] if "duration_seconds" in data else nested.get("duration_seconds"))
    tel_model = sanitize_telemetry_model(data["model"] if "model" in data else nested.get("model"))
    tel_effort = sanitize_telemetry_effort(data["effort"] if "effort" in data else nested.get("effort"))
    raw_tel_sev = None if diff_truncated else sanitize_severity_counts(data["severity_counts"] if "severity_counts" in data else nested.get("severity_counts"), case_insensitive=True)
    is_legacy_or_trunc = raw_trunc or (not used_structured and (findings_truncated or legacy_fallback or raw_verdict == "blocked"))
    full_structured = used_structured and raw_src is not None and not diff_truncated and not raw_trunc and findings_count is not None and len(raw_src) == findings_count
    sev_contradicts_slice = raw_tel_sev is not None and any(raw_tel_sev[k] < slice_sev[k] for k in SEVERITY_COUNT_KEYS)
    sev_contradicts_total = raw_tel_sev is not None and (
        (findings_count is not None and (raw_tel_sev != slice_sev if full_structured else sum(raw_tel_sev.values()) != findings_count))
        or (raw_total is not None and findings_count is None)
    )
    if sev_contradicts_slice or sev_contradicts_total:
        findings_count, tel_sev = None, None
        if payload_findings is not None:
            findings_truncated = True
    else:
        tel_sev = raw_tel_sev
        if tel_sev is not None and (
            (not used_structured and findings_count is None)
            or sum(tel_sev.values()) > 1_000_000
            or (is_legacy_or_trunc and (raw_src is not None or source_len > 0) and sum(tel_sev.values()) <= source_len)
        ):
            tel_sev = None
        if tel_sev is None and full_structured and sum(slice_sev.values()) == findings_count:
            tel_sev = dict(slice_sev)
    summary = _sanitize_summary(nested.get("summary") or data.get("summary"), lane=lane, verdict=raw_verdict, findings_count=findings_count)
    with _guard("invalid_verdict_artifact", AuditDispatchError): return AuditVerdictPayload(repo=repo, pr_number=pr_number, head_sha=head_sha, lane=lane, verdict=raw_verdict, digest=digest_hex, summary=summary, findings_count=findings_count, findings=payload_findings, findings_truncated=findings_truncated, duration_seconds=tel_duration, model=tel_model, effort=tel_effort, severity_counts=tel_sev)  # noqa: E701
def _terminate_process_group(proc: subprocess.Popen[bytes], *, grace_seconds: float) -> None:
    proc.poll()
    if os.name != "posix":
        for fn, t in ((proc.terminate, max(0.05, grace_seconds)), (proc.kill, 5.0)):
            if proc.poll() is None:
                with suppress(OSError, subprocess.TimeoutExpired): fn(); proc.wait(timeout=t)  # noqa: E701, E702
        return
    for sig, wait_s in ((signal.SIGTERM, max(0.05, grace_seconds)), (signal.SIGKILL, 5.0)):
        try: os.killpg(proc.pid, sig)  # noqa: E701
        except (ProcessLookupError, OSError): return  # noqa: E701
        end = time.monotonic() + wait_s
        if proc.poll() is None:
            with suppress(subprocess.TimeoutExpired): proc.wait(timeout=max(0.05, end - time.monotonic()))  # noqa: E701
        while time.monotonic() < end:
            try: os.killpg(proc.pid, 0)  # noqa: E701
            except ProcessLookupError: return  # noqa: E701
            except OSError: break  # noqa: E701
            time.sleep(0.02)
def _submit_with_retry(client: WorkerControlPlaneClient, payload: Mapping[str, Any], *, attempts: int = 3, cancel_event: threading.Event | None = None) -> dict[str, Any] | None:
    for idx in range(attempts):
        if cancel_event is not None and cancel_event.is_set(): return None  # noqa: E701
        try:
            resp = client.submit_verdict(payload)
            _req(resp.get("ok") is not False, "control-plane rejected verdict", err=WorkerControlPlaneError)
            return resp
        except WorkerControlPlaneError as exc:
            if cancel_event is not None and cancel_event.is_set(): return None  # noqa: E701
            if (exc.status_code is not None and 400 <= exc.status_code < 500) or str(exc) == "control-plane rejected verdict" or idx + 1 >= attempts: raise  # noqa: E701
            if cancel_event.wait(0.5 * (idx + 1)) if cancel_event is not None else time.sleep(0.5 * (idx + 1)): return None  # noqa: E701
    raise WorkerControlPlaneError("verdict submission exhausted retries")
@contextmanager
def _heartbeat_guard(*, client: WorkerControlPlaneClient, lease_token: str, worker_id: str, version: str, host: str, active_jobs_fn: Callable[[], int], interval: float, lanes: Sequence[str] | None = None, lane_health_fn: Callable[[], Mapping[str, str] | None] | None = None) -> Iterator[threading.Event]:
    done_event, cancel_event = threading.Event(), threading.Event()
    def _loop() -> None:
        while not done_event.wait(interval):
            hb_kw: dict[str, Any] = {"version": version, "host": host, "active_jobs": active_jobs_fn(), "lanes": lanes}
            if lane_health_fn is not None and (lh := lane_health_fn()) is not None:
                hb_kw["lane_health"] = lh
            try: cancelled = client.heartbeat(lease_token, worker_id, **hb_kw).get("cancelled") is True  # noqa: E701
            except WorkerControlPlaneError as exc: cancelled = exc.status_code in {404, 409, 410}  # noqa: E701
            if cancelled: cancel_event.set(); return  # noqa: E701, E702
    hb = threading.Thread(target=_loop, daemon=True); hb.start()  # noqa: E702
    try: yield cancel_event  # noqa: E701
    finally: done_event.set(); hb.join(timeout=2.0)  # noqa: E701, E702
def run_job(job: Mapping[str, Any], *, client: WorkerControlPlaneClient, mirror_manager: BareMirrorManager, worker_id: str, worker_env: Mapping[str, str], version: str = __version__, host: str | None = None, active_jobs_fn: Callable[[], int] = lambda: 1, heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS, job_timeout_seconds: float = DEFAULT_JOB_TIMEOUT_SECONDS, kill_grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS, command_builder: Callable[..., Sequence[str]] | None = None, source_home: Path | None = None, allowed_lanes: Sequence[str] | None = None) -> JobResult:
    """Execute one claimed audit job with isolated checkout/HOME, continuous heartbeat cancellation, and verdict POST."""
    resolved_host, lease_token = host or socket.gethostname(), _req(bool(tok := str(job.get("lease_token") or "").strip()), "claimed job missing lease_token", tok)
    repo, pr_number, head_sha, raw_lane = validate_repo_slug(str(job.get("repo") or "")), validate_pr_number(job.get("pr_number")), validate_head_sha(str(job.get("head_sha") or "")), str(job.get("lane") or "")
    def _infra(code: str, lane_name: str, cancel_ev: threading.Event | None = None) -> JobResult:
        safe, submitted = (code if _ERROR_CODE_RE.fullmatch(code) else "worker_infra_error"), {"ok": True}
        with suppress(WorkerControlPlaneError): submitted = _submit_with_retry(client, {"lease_token": lease_token, "worker_id": worker_id, "repo": repo, "pr_number": pr_number, "head_sha": head_sha, "lane": lane_name, "infra_error": True, "error_code": safe}, cancel_event=cancel_ev)  # noqa: E701
        return JobResult("cancelled", repo, pr_number, head_sha, lane_name) if submitted is None else JobResult("infra_error", repo, pr_number, head_sha, lane_name, error_code=safe)
    try:
        lane = normalize_lane(raw_lane)
        norm_lanes = tuple(dict.fromkeys(normalize_lane(x) for x in allowed_lanes)) if allowed_lanes is not None else None
        _req(norm_lanes is None or lane in norm_lanes, "lane not enabled on worker")
    except WorkerError: return _infra("unsupported_lane", raw_lane)  # noqa: E701
    job_root, deadline = Path(tempfile.mkdtemp(prefix="cm-job-")), time.monotonic() + job_timeout_seconds; os.chmod(job_root, 0o700)  # noqa: E702
    raw_clone_val = job.get("clone_token")
    clone_token: str | None = None
    eff_token: str | None = None
    try:
        with ExitStack() as stack:
            lane_health_fn = (lambda: _safe_probe_lane_health(norm_lanes, worker_env)) if norm_lanes is not None else None
            cancel_event = stack.enter_context(_heartbeat_guard(client=client, lease_token=lease_token, worker_id=worker_id, version=version, host=resolved_host, active_jobs_fn=active_jobs_fn, interval=heartbeat_interval_seconds, lanes=norm_lanes, lane_health_fn=lane_health_fn))
            stage = "env_setup_failed"
            try:
                if raw_clone_val is not None:
                    _req(isinstance(raw_clone_val, str), "clone_token must be a string")
                    if raw_clone_val.strip(): clone_token = _validate_secret_token(raw_clone_val.strip(), "clone_token")  # noqa: E701
                static_token = (str(worker_env.get("GITHUB_TOKEN") or worker_env.get("GH_TOKEN") or "").strip() or None)
                eff_token = clone_token or static_token
                exec_token = eff_token or (str(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip() or None)
                use_ambient_agy = lane == "antigravity" and allow_ambient_antigravity_home(worker_env)
                home_env, artifact_dir = prepare_ephemeral_audit_home(job_root / "env", provider=lane, source_home=None if use_ambient_agy else source_home, auth_relpaths=() if use_ambient_agy else None), job_root / "verdicts"
                if use_ambient_agy:
                    home_env["HOME"] = str(source_home if source_home is not None else Path.home())
                    if os.name != "posix": home_env["USERPROFILE"] = home_env["HOME"]  # noqa: E701
                artifact_dir.mkdir(mode=0o700, parents=True, exist_ok=True); stage = "checkout_failed"  # noqa: E702
                worktree_path = stack.enter_context(mirror_manager.checkout(repo, pr_number=pr_number, head_sha=head_sha, worktree_root=job_root, timeout_seconds=max(1.0, deadline - time.monotonic()), github_token=eff_token))
                if cancel_event.is_set() or time.monotonic() >= deadline: return JobResult("cancelled", repo, pr_number, head_sha, lane) if cancel_event.is_set() else _infra("executor_timeout", lane, cancel_event)  # noqa: E701
                stage = "executor_launch_failed"
                use_token_stdin = command_builder is None and bool(exec_token)
                argv = list(build_auditor_argv(lane, repo=repo, pr_number=pr_number, head_sha=head_sha, worktree_path=worktree_path, artifact_dir=artifact_dir, github_token_stdin=use_token_stdin) if command_builder is None else command_builder(lane, repo=repo, pr_number=pr_number, head_sha=head_sha, worktree_path=worktree_path, artifact_dir=artifact_dir))
                child_env = build_auditor_env(lane, home_env=home_env, artifact_dir=artifact_dir, worker_env=worker_env, source_home=source_home, has_github_token=bool(exec_token))
                exec_started = time.monotonic()
                proc = subprocess.Popen(argv, shell=False, cwd=str(job_root), env=child_env, stdin=subprocess.PIPE if use_token_stdin else subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"))
                if use_token_stdin and proc.stdin is not None:
                    try:
                        proc.stdin.write(f"{exec_token}\n".encode("utf-8"))
                        proc.stdin.flush()
                    except OSError:
                        pass
                    finally:
                        with suppress(OSError): proc.stdin.close()  # noqa: E701
            except (WorkerError, OSError, ValueError): return JobResult("cancelled", repo, pr_number, head_sha, lane) if cancel_event.is_set() else _infra(stage, lane, cancel_event)  # noqa: E701
            timed_out = False
            try:
                while proc.poll() is None and not (cancel_event.is_set() or (timed_out := time.monotonic() >= deadline)): cancel_event.wait(0.05)  # noqa: E701
            finally: _terminate_process_group(proc, grace_seconds=kill_grace_seconds)  # noqa: E701
            exec_duration = sanitize_duration_seconds(time.monotonic() - exec_started)
            if cancel_event.is_set() or timed_out or proc.returncode != 0: return JobResult("cancelled", repo, pr_number, head_sha, lane) if cancel_event.is_set() else _infra("executor_timeout" if timed_out else "executor_failed", lane, cancel_event)  # noqa: E701
            try: verdict = _parse_verdict_artifact(artifact_dir, repo=repo, pr_number=pr_number, head_sha=head_sha, lane=lane)  # noqa: E701
            except WorkerError as exc: return _infra(str(exc), lane, cancel_event)  # noqa: E701
            base_payload: dict[str, Any] = {"schema": AUDIT_VERDICT_SCHEMA, "lease_token": lease_token, "worker_id": worker_id, "repo": verdict.repo, "pr_number": verdict.pr_number, "head_sha": verdict.head_sha, "lane": verdict.lane, "verdict": verdict.verdict, "digest": verdict.digest, "summary": verdict.summary, **({"findings_count": verdict.findings_count} if verdict.findings_count is not None else {})}
            findings_payload: dict[str, Any] = {"findings": [dict(item) for item in verdict.findings], "findings_truncated": verdict.findings_truncated} if (verdict.verdict != "pass" and verdict.findings) else {}
            telemetry_payload: dict[str, Any] = {}
            for key, val in (
                ("duration_seconds", verdict.duration_seconds if verdict.duration_seconds is not None else exec_duration),
                ("model", verdict.model or _resolve_lane_env(_LANE_MODEL_ENV_KEYS, sanitize_telemetry_model, lane, worker_env)),
                ("effort", verdict.effort or _resolve_lane_env(_LANE_EFFORT_ENV_KEYS, sanitize_telemetry_effort, lane, worker_env)),
                ("severity_counts", dict(verdict.severity_counts) if verdict.severity_counts is not None else None),
            ):
                if val is not None: telemetry_payload[key] = val  # noqa: E701
            candidates = ([{**base_payload, **findings_payload, **telemetry_payload}] if (findings_payload or telemetry_payload) else []) + ([{**base_payload, **findings_payload}] if (findings_payload and telemetry_payload) else []) + [base_payload]
            submitted: dict[str, Any] | None = None
            for idx, payload_candidate in enumerate(candidates):
                try:
                    submitted = _submit_with_retry(client, payload_candidate, cancel_event=cancel_event)
                    break
                except WorkerControlPlaneError as exc:
                    if exc.status_code != 400 or idx + 1 >= len(candidates): raise  # noqa: E701
            return JobResult("cancelled", repo, pr_number, head_sha, lane) if submitted is None else JobResult("completed", verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, verdict=verdict.verdict)
    except WorkerControlPlaneError as exc:
        raise WorkerControlPlaneError(_redact_secret(str(exc), clone_token, eff_token), status_code=exc.status_code) from None
    except Exception as exc:
        safe = _redact_secret(str(exc), clone_token, eff_token)
        if safe != str(exc): raise WorkerError(safe) from None  # noqa: E701
        raise
    finally:
        with suppress(OSError): cleanup_ephemeral_audit_home(job_root)  # noqa: E701
        shutil.rmtree(job_root, ignore_errors=True)
class WorkerDaemon:
    """Concurrent long-polling worker daemon with graceful shutdown and exponential backoff."""
    def __init__(self, *, client: WorkerControlPlaneClient, mirror_manager: BareMirrorManager, worker_id: str, lanes: Sequence[str], worker_env: Mapping[str, str], concurrency: int = DEFAULT_CONCURRENCY, wait_seconds: int = DEFAULT_CLAIM_WAIT_SECONDS, heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS, job_timeout_seconds: float = DEFAULT_JOB_TIMEOUT_SECONDS, kill_grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS, version: str = __version__, host: str | None = None, stop_event: threading.Event | None = None, command_builder: Callable[..., Sequence[str]] | None = None, source_home: Path | None = None) -> None:
        _req(type(concurrency) is int and 1 <= concurrency <= MAX_CONCURRENCY and type(wait_seconds) is int and 1 <= wait_seconds <= 60, f"concurrency must be 1..{MAX_CONCURRENCY} and wait_seconds 1..60")
        self.heartbeat_interval_seconds, self.job_timeout_seconds, self.kill_grace_seconds = _pos_float(heartbeat_interval_seconds, "heartbeat_interval_seconds"), _pos_float(job_timeout_seconds, "job_timeout_seconds"), _pos_float(kill_grace_seconds, "kill_grace_seconds")
        self.client, self.mirror_manager, self.worker_id = client, mirror_manager, validate_worker_id(worker_id)
        self.lanes = _req(bool(ls := tuple(dict.fromkeys(normalize_lane(x) for x in lanes))), "at least one supported worker lane is required", ls)
        self.worker_env, self.concurrency, self.wait_seconds, self.version, self.host, self.stop_event = {k: v for k, v in worker_env.items() if k != WORKER_TOKEN_ENV_KEY}, concurrency, wait_seconds, version, host or socket.gethostname(), stop_event or threading.Event()
        self._command_builder, self._source_home, self._lock, self._active = command_builder, source_home, threading.Lock(), 0
    def _run_tracked(self, job: Mapping[str, Any]) -> JobResult:
        with self._lock: self._active += 1  # noqa: E701
        try: return run_job(job, client=self.client, mirror_manager=self.mirror_manager, worker_id=self.worker_id, worker_env=self.worker_env, version=self.version, host=self.host, active_jobs_fn=lambda: self._active, heartbeat_interval_seconds=self.heartbeat_interval_seconds, job_timeout_seconds=self.job_timeout_seconds, kill_grace_seconds=self.kill_grace_seconds, command_builder=self._command_builder, source_home=self._source_home, allowed_lanes=self.lanes)  # noqa: E701
        finally:
            with self._lock: self._active -= 1  # noqa: E701
    def run(self, *, once: bool = False) -> list[JobResult]:
        results: deque[JobResult] = deque(maxlen=MAX_RETAINED_RESULTS)
        in_flight, backoff = set(), 1.0
        def _collect(futs: Any) -> None:
            for fut in futs:
                in_flight.discard(fut)
                try: results.append(fut.result())  # noqa: E701
                except Exception as exc:
                    safe = _redact_secret(str(exc), self.worker_env.get("GITHUB_TOKEN"), self.worker_env.get("GH_TOKEN"))
                    if once:
                        if safe != str(exc): raise WorkerError(safe) from None  # noqa: E701
                        raise
                    print(f"worker job error: {safe}", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            try:
                while not self.stop_event.is_set():
                    _collect([f for f in in_flight if f.done()])
                    if len(in_flight) >= self.concurrency:
                        wait(in_flight, timeout=0.5, return_when=FIRST_COMPLETED); continue  # noqa: E702
                    try: job, backoff = self.client.claim(self.worker_id, self.lanes, version=self.version, host=self.host, active_jobs=self._active, wait_seconds=self.wait_seconds, lane_health=_safe_probe_lane_health(self.lanes, self.worker_env)), 1.0  # noqa: E701
                    except WorkerControlPlaneError:
                        if once: raise  # noqa: E701
                        self.stop_event.wait(backoff); backoff = min(backoff * 2.0, 30.0); continue  # noqa: E702
                    if job is not None: in_flight.add(pool.submit(self._run_tracked, job))  # noqa: E701
                    if once: break  # noqa: E701
            finally: _collect(as_completed(list(in_flight)))  # noqa: E701
        return list(results)
@contextmanager
def _authenticated_pr_worktree_git(pr_worktree: Any, repo_path: Path, *, token: str | None, gh_config_dir: str | None) -> Iterator[None]:
    orig = pr_worktree.run_git
    if not orig(repo_path, ["remote", "get-url", "origin"], check=False).stdout.strip().startswith("https://github.com/"):
        yield; return  # noqa: E702
    def _wrapped(rp: Path, args: Sequence[str], *, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        if not (args and args[0] == "fetch"): return orig(rp, args, check=check, timeout=timeout)  # noqa: E701
        try:
            return subprocess.run(["git", "-c", "protocol.ext.allow=never", "-C", str(rp), *args], capture_output=True, text=True, check=check, timeout=timeout, env=_github_git_env(github_https=True, github_token=token, gh_config_dir=gh_config_dir), stdin=subprocess.DEVNULL)
        except subprocess.CalledProcessError as exc:
            raise subprocess.CalledProcessError(exc.returncode, exc.cmd, output=_redact_process_stream(exc.output, token), stderr=_redact_process_stream(exc.stderr, token)) from None
        except subprocess.TimeoutExpired as exc:
            raise subprocess.TimeoutExpired(exc.cmd, exc.timeout, output=_redact_process_stream(exc.output, token), stderr=_redact_process_stream(exc.stderr, token)) from None
        except OSError as exc:
            raise WorkerError(_redact_secret(f"git fetch failed: {exc}", token)) from None
    pr_worktree.run_git = _wrapped
    try: yield  # noqa: E701
    finally: pr_worktree.run_git = orig  # noqa: E701
_DEFAULT_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}\Z")
def _read_default_branch_include_structured_findings(pr_meta: Mapping[str, Any], repo_path: Path, *, pr_worktree: Any, cm_config: Any) -> bool:
    pr_base = pr_meta.get("base") if isinstance(pr_meta, Mapping) else None
    base_repo = pr_base.get("repo") if isinstance(pr_base, Mapping) else None
    raw_branch = base_repo.get("default_branch") if isinstance(base_repo, Mapping) else None
    if not isinstance(raw_branch, str) or raw_branch != raw_branch.strip() or not raw_branch or _SHA40_RE.fullmatch(raw_branch.lower()) or not _DEFAULT_BRANCH_RE.fullmatch(raw_branch) or ".." in raw_branch or "//" in raw_branch or raw_branch.startswith(("-", "/")) or raw_branch.endswith(("/", ".lock")) or raw_branch.lower().startswith(("refs/pull/", "pull/")):
        return False
    run_git = lambda rp, a: pr_worktree.run_git_text(rp, a)  # noqa: E731
    try:
        if pr_worktree.run_git(repo_path, ["fetch", "--no-tags", "origin", f"refs/heads/{raw_branch}"], check=False).returncode != 0:
            return False
        default_sha = pr_worktree.run_git_text(repo_path, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"]).strip().lower()
        if not _SHA40_RE.fullmatch(default_sha):
            return False
        default_cfg, _ = cm_config.read_trusted_repo_config(repo_path, default_sha, run_git)
    except Exception:
        return False
    return isinstance(default_cfg, Mapping) and isinstance(pub_cfg := default_cfg.get("publication"), Mapping) and pub_cfg.get("include_structured_findings") is True
def _exec_lane_job(lane: str, *, repo: str, pr_number: int, head_sha: str, repo_path: Path, verdict_out: Path, github_token_stdin: bool = False) -> int:
    from .provider_runners.github_auth import resolve_github_token_from_env_or_gh, resolve_github_token_from_stdin_or_env
    os.environ.pop(GIT_TOKEN_ENV_KEY, None)
    gh_cfg = os.environ.pop("GH_CONFIG_DIR", None)
    tok = resolve_github_token_from_stdin_or_env(github_token_stdin)
    if isinstance(tok, str): tok = tok.strip() or None  # noqa: E701
    if not tok and not github_token_stdin:
        if gh_cfg: os.environ["GH_CONFIG_DIR"] = gh_cfg  # noqa: E701
        try: tok = resolve_github_token_from_env_or_gh()  # noqa: E701
        finally: os.environ.pop("GH_CONFIG_DIR", None)  # noqa: E701
    canonical, token = normalize_lane(lane), _validate_secret_token(_req(bool(tok), "GITHUB_TOKEN or authenticated gh CLI required", tok), "github_token")
    try: return _exec_lane_job_with_token(canonical, token=token, gh_cfg=gh_cfg, repo=repo, pr_number=pr_number, head_sha=head_sha, repo_path=repo_path, verdict_out=verdict_out)  # noqa: E701
    except WorkerError as exc: raise WorkerError(_redact_secret(str(exc), token)) from None  # noqa: E701
    except Exception as exc: raise WorkerError(_redact_secret(f"{type(exc).__name__}: {exc}", token)) from None  # noqa: E701
def _exec_lane_job_with_token(canonical: str, *, token: str, gh_cfg: str | None, repo: str, pr_number: int, head_sha: str, repo_path: Path, verdict_out: Path) -> int:
    from . import config as cm_config, effort_tier, policy_profiles as cm_policy_profiles
    from .provider_runners import github_pr, pr_worktree
    pr_meta = github_pr.fetch_pull_request(repo, pr_number, token=token)
    pr_base = pr_meta.get("base") if isinstance(pr_meta, Mapping) else {}
    raw_base_branch = pr_base.get("ref") if isinstance(pr_base, Mapping) else None
    base_sha = str(pr_base.get("sha") or "").strip() if isinstance(pr_base, Mapping) else ""
    _req(pr_worktree.is_safe_branch_ref(raw_base_branch) and bool(base_sha), "GitHub pull request response did not include a valid base.ref and base.sha")
    base_branch = str(raw_base_branch)
    base_ref_name = f"origin/{base_branch}"
    live_base_sha = github_pr.fetch_branch_head_sha(repo, base_branch, token=token)
    _req(isinstance(live_base_sha, str) and bool(_SHA40_RE.fullmatch(live_base_sha.strip().lower())), "GitHub base branch head SHA unavailable")
    with _authenticated_pr_worktree_git(pr_worktree, repo_path, token=token, gh_config_dir=gh_cfg):
        verified_base = pr_worktree.fetch_base_ref_sha(repo_path, base_ref_name, expected_base_sha=live_base_sha, expected_base_ref=base_branch)
        _req(pr_worktree.verify_base_sha_is_ancestor(repo_path, base_sha, verified_base, authoritative_base_sha=live_base_sha), "local base revision does not match PR base SHA")
        run_git = lambda rp, a: pr_worktree.run_git_text(rp, a)  # noqa: E731
        t_blockers, t_profile = cm_config.load_trusted_audit_policy(repo_path, verified_base, run_git)
        raw_cfg, _ = cm_config.read_trusted_repo_config(repo_path, verified_base, run_git)
        include_findings = _read_default_branch_include_structured_findings(pr_meta, repo_path, pr_worktree=pr_worktree, cm_config=cm_config)
        wt_roots = collect_path_roots(repo_path)
        raw_rules = (raw_cfg.get("audit") or {}).get("path_profile_rules") if isinstance(raw_cfg, Mapping) and isinstance(raw_cfg.get("audit"), Mapping) else None
        path_rules = cm_policy_profiles.parse_path_profile_rules(raw_rules) if raw_rules else {}
        if canonical in {"codex", "claude"}:
            from . import claude_audit_pr, codex_audit_pr
            audit_started = time.monotonic()
            if canonical == "codex":
                codex_effort: str | None = None
                with suppress(Exception): codex_effort = sanitize_telemetry_effort(effort_tier.resolve_trusted_effort_for_git_diff(repo_path, verified_base, head_sha, run_git, path_profile_rules=path_rules or None))  # noqa: E701
                res = codex_audit_pr.audit_pr(codex_audit_pr.AuditConfig(github_token=token, repo_paths={repo: repo_path}, codex_cli_path=os.environ.get("CODEX_CLI_PATH", codex_audit_pr.DEFAULT_CODEX_CLI_PATH), base_ref=base_ref_name, verified_base_sha=verified_base, policy_profile=t_profile, path_profile_rules=path_rules, blocker_severities=t_blockers, allow_docs_only_narrowing=True, effort=codex_effort, disable_venv=True, dry_run=True), repo, pr_number)
                tel_model = sanitize_telemetry_model(getattr(res, "model", None)) or _resolve_lane_env(_LANE_MODEL_ENV_KEYS, sanitize_telemetry_model, "codex", os.environ)
                tel_effort, explicit_effort = sanitize_telemetry_effort(getattr(res, "effort", None)) or codex_effort, True
            else:
                claude_model = os.environ.get("CLAUDE_AUDIT_MODEL", claude_audit_pr.DEFAULT_CLAUDE_MODEL)
                explicit_effort = claude_audit_pr.CLAUDE_EFFORT_ENV_VAR in os.environ
                claude_effort_cfg = claude_audit_pr.resolve_claude_effort(None) if explicit_effort else claude_audit_pr._DEFAULT_EFFORT_VALUE
                res = claude_audit_pr.audit_pr(claude_audit_pr.ClaudeAuditConfig(github_token=token, repo_paths={repo: repo_path}, claude_cli_path=os.environ.get("CLAUDE_CLI_PATH", claude_audit_pr.DEFAULT_CLAUDE_CLI_PATH), model=claude_model, effort=claude_effort_cfg, base_ref=base_ref_name, verified_base_sha=verified_base, policy_profile=t_profile, path_profile_rules=path_rules, blocker_severities=t_blockers, allow_docs_only_narrowing=True, dry_run=True), repo, pr_number)
                tel_model = sanitize_telemetry_model(getattr(res, "model", None)) or sanitize_telemetry_model(claude_model)
                tel_effort = sanitize_telemetry_effort(getattr(res, "effort", None)) or (sanitize_telemetry_effort(claude_effort_cfg) if explicit_effort else None)
            duration_s = sanitize_duration_seconds(time.monotonic() - audit_started)
            raw_list = list(res.parsed.structured_findings if canonical == "codex" else res.parsed.findings) if res.parsed else []
            eff_b = res.parsed.blocker_severities if res.parsed else None
            omit_p2 = res.verdict == "BLOCKED" and eff_b is not None and "P2" not in eff_b and (t_blockers is None or "P2" in t_blockers)
            findings = [normalize_structured_finding(it, lane=canonical, roots=wt_roots) if isinstance(it, Mapping) else it for it in raw_list if not (omit_p2 and isinstance(it, Mapping) and str(it.get("severity") or "").strip().upper() == "P2")]
            findings.sort(key=lambda it: publication.FINDING_SEVERITY_RANK.get(str(it.get("severity") or "").strip().upper(), 4) if isinstance(it, Mapping) else 4)
            if tel_effort is None and not explicit_effort:
                with suppress(Exception): tel_effort = sanitize_telemetry_effort(effort_tier.resolve_trusted_effort_for_git_diff(repo_path, verified_base, head_sha, run_git, path_profile_rules=path_rules or None))  # noqa: E701
                if tel_effort is None and canonical == "claude": tel_effort = sanitize_telemetry_effort(claude_audit_pr.DEFAULT_CLAUDE_EFFORT)  # noqa: E701
            semantic = {"lane_id": canonical, "repo": res.repo, "pr_number": res.pr_number, "head_sha_start": res.head_sha_start, "head_sha_end": res.head_sha_end, "verdict": res.verdict, "findings": findings, "findings_total": len(findings), "include_structured_findings": include_findings}
            artifact = {**semantic, "digest": publication.digest(publication.canonical(semantic)), **_artifact_telemetry(raw_findings=findings, duration_s=duration_s, model=tel_model, effort=tel_effort)}
        else:
            from . import antigravity_cli_audit_pr as agy, threat_model as cm_threat_model
            changed = [p for p in pr_worktree.run_git_text(repo_path, ["diff", "--no-renames", "--name-only", "-z", f"{verified_base}...HEAD"]).split("\0") if p]
            _, eff_blockers, _ = cm_config.resolve_live_blocker_policy(t_profile, path_rules or None, t_blockers, changed)
            eff_blockers, docs_only_applied = cm_config.resolve_docs_only_blocker_severities(repo_path, verified_base, head_sha, run_git, effective_blockers=eff_blockers, path_profile_rules=path_rules or None)
            default_sha = cm_threat_model.resolve_verified_pr_default_branch_sha(pr_meta, repo_root=repo_path, fetch_branch_head_sha=lambda b: github_pr.fetch_branch_head_sha(repo, b, token=token), audited_head_sha=head_sha)
            agy_effort = None if os.environ.get(agy.ANTIGRAVITY_EFFORT_ENV_VAR, "").strip() else effort_tier.resolve_trusted_effort_for_git_diff(repo_path, verified_base, head_sha, run_git, path_profile_rules=path_rules or None)
            audit_started = time.monotonic()
            payload = agy.run_antigravity_cli_audit(repo=repo, pr_number=pr_number, github_token=token, command=os.environ.get("ANTIGRAVITY_CLI_COMMAND", agy.DEFAULT_ANTIGRAVITY_COMMAND), expected_head_sha=head_sha, repo_path=repo_path, base_ref=verified_base, verified_default_branch_sha=default_sha, allow_ambient_home=allow_ambient_antigravity_home(os.environ), isolate_home=True, effort=agy_effort)
            duration_s = sanitize_duration_seconds(payload.get("duration_seconds")) or sanitize_duration_seconds(time.monotonic() - audit_started)
            verdict_upper, _, _ = agy.format_antigravity_audit_comment(payload, merge_authority=True, blocker_severities=eff_blockers)
            v_obj, diag = (payload.get("verdict") if isinstance(payload.get("verdict"), Mapping) else {}), (payload.get("diagnostics") if isinstance(payload.get("diagnostics"), Mapping) else {})
            raw_list = list(v_obj.get("findings") or []) if isinstance(v_obj.get("findings"), list) else []
            omit_p2 = docs_only_applied and verdict_upper == "BLOCKED" and "P2" not in eff_blockers
            findings = [normalize_structured_finding(it, lane=_FINDING_ID_LANES["antigravity"], roots=wt_roots) if isinstance(it, Mapping) else it for it in raw_list if not (omit_p2 and isinstance(it, Mapping) and str(it.get("severity") or "").strip().upper() == "P2")]
            findings.sort(key=lambda it: publication.FINDING_SEVERITY_RANK.get(str(it.get("severity") or "").strip().upper(), 4) if isinstance(it, Mapping) else 4)
            tel_model = sanitize_telemetry_model(payload.get("model")) or _resolve_lane_env(_LANE_MODEL_ENV_KEYS, sanitize_telemetry_model, "antigravity", os.environ) or sanitize_telemetry_model(agy.DEFAULT_ANTIGRAVITY_MODEL)
            tel_effort = sanitize_telemetry_effort(payload.get("effort")) or sanitize_telemetry_effort(agy_effort) or _resolve_lane_env(_LANE_EFFORT_ENV_KEYS, sanitize_telemetry_effort, "antigravity", os.environ)
            semantic = {"lane_id": "antigravity", "repo": repo, "pr_number": pr_number, "head_sha_start": str(payload.get("head_sha") or ""), "head_sha_end": str(payload.get("head_sha_end") or payload.get("head_sha") or ""), "verdict": verdict_upper, "findings": findings, "findings_total": len(findings), "include_structured_findings": include_findings, "diff_truncated": diag.get("diff_truncated") is not False, "returncode": payload.get("returncode")}
            artifact = {**semantic, "digest": publication.digest(publication.canonical(semantic)), **_artifact_telemetry(raw_findings=findings, duration_s=duration_s, model=tel_model, effort=tel_effort)}
    verdict_out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    verdict_out.write_text(json.dumps(artifact, sort_keys=True) + "\n", encoding="utf-8")
    return 0
DEFAULT_WORKER_STATE_REL, MAX_WORKER_STATE_BYTES = Path(".local/state/code-mower/worker-state.json"), 4096
def _resolve_state_home(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    if home is not None: return Path(os.path.abspath(str(home)))  # noqa: E701
    eff = os.environ if env is None else env
    if raw := str(eff.get("HOME") or (eff.get("USERPROFILE") if os.name == "nt" else "") or "").strip(): return Path(os.path.abspath(raw))  # noqa: E701
    return Path(os.path.abspath(str(Path.home())))
def resolve_worker_state_path(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    return _resolve_state_home(home, env) / DEFAULT_WORKER_STATE_REL
def _open_safe_state_dir(base_home: Path, *, create: bool) -> int | None:
    parts = DEFAULT_WORKER_STATE_REL.parent.parts
    if os.name != "posix":
        cur = base_home
        for part in parts:
            cur = cur / part
            if not os.path.lexists(cur):
                if not create: return None  # noqa: E701
                cur.mkdir(mode=0o700, exist_ok=True)
            st = os.lstat(cur)
            _req(not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode), f"refusing symlinked or non-directory worker state dir: {cur}")
        return None
    euid, d_flags, cur_fd = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0), None
    try:
        try: cur_fd = os.open(base_home, d_flags)  # noqa: E701
        except FileNotFoundError: return None if not create else _req(False, f"worker state home directory not found: {base_home}")  # noqa: E701
        for part in parts:
            if create:
                with suppress(FileExistsError): os.mkdir(part, 0o700, dir_fd=cur_fd)  # noqa: E701
            try: nxt_fd = os.open(part, d_flags | getattr(os, "O_NOFOLLOW", 0), dir_fd=cur_fd)  # noqa: E701
            except FileNotFoundError:
                if not create: os.close(cur_fd); cur_fd = None; return None  # noqa: E701, E702
                raise
            st = os.fstat(nxt_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid or (st.st_mode & 0o022) != 0:
                os.close(nxt_fd)
                raise WorkerError(f"worker state directory component {part!r} has unsafe type, ownership, or permissions")
            os.close(cur_fd)
            cur_fd = nxt_fd
        res_fd, cur_fd = cur_fd, None
        return res_fd
    except OSError as exc:
        raise WorkerError(f"cannot access worker state directory: {exc.strerror or exc}") from exc
    finally:
        if cur_fd is not None:
            with suppress(OSError): os.close(cur_fd)  # noqa: E701
def _finite_nonneg_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)): return None  # noqa: E701
    try: val = float(raw)  # noqa: E701
    except OverflowError: return None  # noqa: E701
    return val if (math.isfinite(val) and val >= 0.0) else None
def _parse_worker_state_bytes(raw: bytes) -> dict[str, Any] | None:
    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out: raise ValueError("duplicate JSON key")  # noqa: E701
            out[k] = v
        return out
    try: data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=lambda _c: (_ for _ in ()).throw(ValueError("invalid JSON constant")))  # noqa: E701
    except (UnicodeDecodeError, ValueError, RecursionError): return None  # noqa: E701
    if not isinstance(data, dict): return None  # noqa: E701
    pid, raw_wid = data.get("pid"), data.get("worker_id")
    if type(pid) is not int or pid <= 0 or not isinstance(raw_wid, str) or raw_wid != raw_wid.strip(): return None  # noqa: E701
    try: valid_wid = validate_worker_id(raw_wid)  # noqa: E701
    except WorkerError: return None  # noqa: E701
    raw_ver = data.get("version")
    ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
    return {"pid": pid, "worker_id": valid_wid, "version": ver, "started_at": _finite_nonneg_float(data.get("started_at"))}
@contextmanager
def _worker_state_lock(dir_fd: int | None, state_dir: Path, *, timeout_seconds: float = 5.0) -> Iterator[None]:
    lock_name = ".worker-state.lock"
    if dir_fd is None:
        with file_locks.exclusive_file_lock(state_dir / lock_name, timeout_seconds=timeout_seconds):
            yield
        return
    fd = os.open(lock_name, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=dir_fd)
    try:
        fst, euid = os.fstat(fd), (os.geteuid() if hasattr(os, "geteuid") else os.getuid())
        _req(stat.S_ISREG(fst.st_mode) and fst.st_uid == euid, "worker state lock has unsafe type or ownership")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "r+b") as handle:
            fd = -1
            with file_locks.exclusive_handle_lock(handle, timeout_seconds=timeout_seconds):
                yield
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
def _read_state_in_dir(target: Path, dir_fd: int | None, *, require_0600: bool) -> tuple[dict[str, Any] | None, os.stat_result | None]:
    fd = -1
    try:
        if os.name != "posix" and target.is_symlink(): return None, None  # noqa: E701
        o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(target.name, o_flags, dir_fd=dir_fd) if dir_fd is not None else os.open(target, o_flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_WORKER_STATE_BYTES: return None, None  # noqa: E701
        if os.name == "posix":
            euid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()
            if fst.st_uid != euid or (require_0600 and (stat.S_IMODE(fst.st_mode) & 0o077) != 0): return None, None  # noqa: E701
        with os.fdopen(fd, "rb") as fh: fd, raw = -1, fh.read(MAX_WORKER_STATE_BYTES + 1)  # noqa: E701
        parsed = _parse_worker_state_bytes(raw) if len(raw) <= MAX_WORKER_STATE_BYTES else None
        return (parsed, fst) if parsed is not None else (None, None)
    except OSError: return None, None  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
def write_worker_state(worker_id: str, *, pid: int | None = None, version: str = __version__, started_at: float | None = None, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    valid_wid = validate_worker_id(worker_id)
    eff_pid = os.getpid() if pid is None else pid
    _req(type(eff_pid) is int and eff_pid > 0, f"invalid worker state pid: {eff_pid!r}")
    _req(isinstance(version, str) and bool(version.strip()), f"invalid worker state version: {version!r}")
    eff_started = time.time() if started_at is None else _req((s := _finite_nonneg_float(started_at)) is not None, f"invalid worker state started_at: {started_at!r}", s)
    base_home = _resolve_state_home(home, env)
    target = base_home / DEFAULT_WORKER_STATE_REL
    data = (json.dumps({"pid": eff_pid, "started_at": eff_started, "version": version.strip(), "worker_id": valid_wid}, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    _req(len(data) <= MAX_WORKER_STATE_BYTES, f"worker state exceeds {MAX_WORKER_STATE_BYTES} bytes")
    dir_fd = _open_safe_state_dir(base_home, create=True)
    flags, fd, tmp_name = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), None, None
    try:
        with _worker_state_lock(dir_fd, target.parent):
            for _ in range(8):
                cand = f".{target.name}.tmp.{os.urandom(8).hex()}"
                try: fd, tmp_name = (os.open(cand, flags, 0o600, dir_fd=dir_fd) if dir_fd is not None else os.open(target.parent / cand, flags, 0o600)), cand; break  # noqa: E701, E702
                except FileExistsError: continue  # noqa: E701
            _req(fd is not None and tmp_name is not None, f"failed to allocate temporary worker state for {target}")
            if os.name == "posix": os.fchmod(fd, 0o600)  # noqa: E701
            with os.fdopen(fd, "wb") as fh: fd = None; fh.write(data); fh.flush(); os.fsync(fh.fileno())  # noqa: E701, E702
            now_st = None
            with suppress(FileNotFoundError): now_st = os.lstat(target.name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(target)  # noqa: E701
            if now_st is not None: _req(not stat.S_ISLNK(now_st.st_mode) and stat.S_ISREG(now_st.st_mode), f"refusing symlinked or non-regular worker state: {target}")  # noqa: E701
            if dir_fd is not None:
                os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd); tmp_name = None  # noqa: E702
                with suppress(OSError): os.fsync(dir_fd)  # noqa: E701
            else: os.replace(target.parent / tmp_name, target); tmp_name = None  # noqa: E701, E702
        return target
    except (OSError, WorkerError, file_locks.FileLockError) as exc:
        with suppress(OSError):
            if fd is not None: os.close(fd)  # noqa: E701
            if tmp_name is not None: os.unlink(tmp_name, dir_fd=dir_fd) if dir_fd is not None else os.unlink(target.parent / tmp_name)  # noqa: E701
        if isinstance(exc, WorkerError): raise  # noqa: E701
        raise WorkerError(f"failed to write worker state {target}: {exc}") from exc
    finally:
        if dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
def read_worker_state(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    base_home, dir_fd = _resolve_state_home(home, env), None
    target = base_home / DEFAULT_WORKER_STATE_REL
    try:
        dir_fd = _open_safe_state_dir(base_home, create=False)
        if (os.name == "posix" and dir_fd is None) or (os.name != "posix" and not os.path.lexists(target)): return None  # noqa: E701
        return _read_state_in_dir(target, dir_fd, require_0600=True)[0]
    except (OSError, WorkerError): return None  # noqa: E701
    finally:
        if dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
def clear_worker_state(*, expected_pid: int | None = None, expected_worker_id: str | None = None, home: Path | None = None, env: Mapping[str, str] | None = None) -> bool:
    eff_pid = os.getpid() if expected_pid is None else expected_pid
    if type(eff_pid) is not int or eff_pid <= 0: return False  # noqa: E701
    base_home, dir_fd = _resolve_state_home(home, env), None
    target = base_home / DEFAULT_WORKER_STATE_REL
    try:
        dir_fd = _open_safe_state_dir(base_home, create=False)
        if (os.name == "posix" and dir_fd is None) or (os.name != "posix" and not os.path.lexists(target)): return False  # noqa: E701
        with _worker_state_lock(dir_fd, target.parent):
            parsed, fst = _read_state_in_dir(target, dir_fd, require_0600=False)
            if parsed is None or fst is None or parsed["pid"] != eff_pid or (expected_worker_id is not None and parsed["worker_id"] != expected_worker_id): return False  # noqa: E701
            lst = os.lstat(target.name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(target)
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode) or (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino): return False  # noqa: E701
            os.unlink(target.name, dir_fd=dir_fd) if dir_fd is not None else os.unlink(target)
            return True
    except (OSError, WorkerError, file_locks.FileLockError): return False  # noqa: E701
    finally:
        if dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
def run_worker_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m code_mower.worker", description="Run the Code Mower audit worker daemon.")
    for flag, kw in (("--control-plane-url", {"default": None}), ("--env-file", {"type": Path, "default": None}), ("--worker-id", {"default": None}), ("--lanes", {"default": ",".join(DEFAULT_LANES)}), ("--concurrency", {"type": int, "default": DEFAULT_CONCURRENCY}), ("--wait-seconds", {"type": int, "default": DEFAULT_CLAIM_WAIT_SECONDS}), ("--heartbeat-interval", {"type": float, "default": DEFAULT_HEARTBEAT_INTERVAL_SECONDS}), ("--job-timeout", {"type": float, "default": DEFAULT_JOB_TIMEOUT_SECONDS}), ("--mirrors-dir", {"type": Path, "default": None}), ("--allow-insecure-localhost", {"action": "store_true"}), ("--once", {"action": "store_true"}), ("--exec-lane", {"default": None, "help": argparse.SUPPRESS}), ("--repo", {"default": None, "help": argparse.SUPPRESS}), ("--pr", {"type": int, "default": None, "help": argparse.SUPPRESS}), ("--head-sha", {"default": None, "help": argparse.SUPPRESS}), ("--repo-path", {"type": Path, "default": None, "help": argparse.SUPPRESS}), ("--verdict-out", {"type": Path, "default": None, "help": argparse.SUPPRESS}), ("--github-token-stdin", {"action": "store_true", "help": argparse.SUPPRESS})): parser.add_argument(flag, **kw)  # noqa: E701
    args, prev_handlers, state_wid = parser.parse_args(argv), {}, None
    try:
        if args.exec_lane is not None: return _exec_lane_job(args.exec_lane, repo=validate_repo_slug(str(args.repo or "")), pr_number=validate_pr_number(args.pr), head_sha=validate_head_sha(str(args.head_sha or "")), repo_path=_req(args.repo_path is not None, "missing --repo-path", args.repo_path), verdict_out=_req(args.verdict_out is not None, "missing --verdict-out", args.verdict_out), github_token_stdin=bool(args.github_token_stdin))  # noqa: E701
        worker_env = load_worker_env(args.env_file)
        base_url, stop_event = (args.control_plane_url or worker_env.get(CONTROL_PLANE_URL_ENV_KEY) or os.environ.get(CONTROL_PLANE_URL_ENV_KEY, "")), threading.Event()
        clone_timeout = _resolve_clone_timeout(env=worker_env if worker_env.get(CLONE_TIMEOUT_ENV_KEY, "").strip() else os.environ)
        resolved_wid = args.worker_id if args.worker_id is not None else default_worker_id(env_file=args.env_file)
        daemon = WorkerDaemon(client=WorkerControlPlaneClient(base_url, worker_env[WORKER_TOKEN_ENV_KEY], allow_insecure_localhost=args.allow_insecure_localhost), mirror_manager=BareMirrorManager(args.mirrors_dir, clone_timeout_seconds=clone_timeout, github_token=worker_env.get("GITHUB_TOKEN") or worker_env.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")), worker_id=resolved_wid, lanes=[x.strip() for x in args.lanes.split(",") if x.strip()], worker_env=worker_env, concurrency=args.concurrency, wait_seconds=args.wait_seconds, heartbeat_interval_seconds=args.heartbeat_interval, job_timeout_seconds=args.job_timeout, stop_event=stop_event, source_home=Path.home())
        if not args.once:
            with suppress(WorkerError, OSError):
                write_worker_state(daemon.worker_id, pid=os.getpid(), version=__version__)
                state_wid = daemon.worker_id
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM): prev_handlers[sig] = signal.getsignal(sig); signal.signal(sig, lambda _s, _f: stop_event.set())  # noqa: E701, E702
        results = daemon.run(once=args.once)
        return 1 if (args.once and any(r.status == "infra_error" for r in results)) else 0
    except WorkerError as exc: print(f"error: {exc}", file=sys.stderr); return 1  # noqa: E701, E702
    finally:
        if state_wid is not None:
            with suppress(WorkerError, OSError): clear_worker_state(expected_pid=os.getpid(), expected_worker_id=state_wid)  # noqa: E701
        for sig, prev in prev_handlers.items(): signal.signal(sig, prev)  # noqa: E701
if __name__ == "__main__": raise SystemExit(run_worker_main())  # noqa: E701
