"""Shared host/repo/smoke validation, path expansion, and venv lock helpers."""

from __future__ import annotations

import errno
import json
import math
import os
import plistlib
import re
import secrets
import shlex
import signal
import stat
import subprocess
import tempfile
import time
import xml.parsers.expat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from . import file_locks
from .claude_cli_environment import isolated_claude_cli_env
from .doctor_checks.common import STATUS_PASS
from .doctor_checks.provider_probe_evaluation import evaluate_json_probe
from .provider_runners.process import cleanup_ephemeral_audit_home, prepare_ephemeral_audit_home

SSH_TIMEOUT, VERIFY_TIMEOUT = 30.0, 15.0
MAX_LOCAL_UPGRADE_SECONDS = 600.0
REMOTE_UPGRADE_SSH_TIMEOUT = MAX_LOCAL_UPGRADE_SECONDS + SSH_TIMEOUT + 60.0
SMOKE_PROVIDERS = ("claude", "codex")
DEFAULT_SMOKE_TIMEOUT, MAX_SMOKE_TIMEOUT = 60.0, 120.0
SMOKE_SCHEMA_VERSION = "code_mower.smoke.v1"
_CLAUDE_SMOKE_ARGV = (
    "claude", "--print", "--output-format", "json", "--no-session-persistence",
    "--setting-sources", "local", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    "--disable-slash-commands", "--tools", "", "--model", "sonnet", "--max-budget-usd", "0.05",
    "Reply with exactly: ok",
)
_CODEX_SMOKE_ARGV = (
    "codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
    "-c", "project_doc_max_bytes=0", "Reply with exactly: ok",
)
_CLAUDE_SMOKE_PROBE_CFG: Mapping[str, Any] = {
    "doctor_probe_expect_json": True,
    "doctor_probe_expect_json_field": "result",
    "doctor_probe_expect_json_value": "ok",
    "doctor_probe_error_fields": ("is_error", "api_error_status"),
    "doctor_probe_auth_status_fields": ("api_error_status",),
}
_AUTH_ERROR_RE = re.compile(
    r"(?:(?:status|http|error|code)[:=\s]*(?:401|403)\b|\b(?:401|403)\s+(?:unauthorized|forbidden)\b|"
    r"unauthorized|forbidden|unauthenticated|not authenticated|not logged in|logged out|"
    r"invalid authentication|authentication failed|authentication credentials|"
    r"invalid api key|missing api key|auth token|oauth|keychain|"
    r"token expired|session expired|login required|please log in)",
    re.IGNORECASE,
)
_CLI_VERSION_RE = re.compile(r"\b(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)\b")
_SMOKE_BASE_ENV_KEYS = frozenset({"PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "HOME", "USERPROFILE", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"})
_SMOKE_PROVIDER_ENV_KEYS: Mapping[str, frozenset[str]] = {
    "claude": frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_EXPIRES_AT", "CLAUDE_AUDIT_MODEL"}),
    "codex": frozenset({"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT", "CODEX_MODEL", "OPENAI_MODEL", "CODE_MOWER_CODEX_MODEL"}),
}
MAX_ENV_FILE_BYTES = 262144
_STRICT_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*\Z")
_UNICODE_LINE_SEPS = frozenset("\x85\u2028\u2029")
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}\Z")
_REMOTE_SSH_EXEC_SH = (
    'PATH="${PATH:-/usr/bin:/bin}:${HOME:+$HOME/.local/bin:}/opt/homebrew/bin:/usr/local/bin"; '
    'export PATH; '
    'if command -v "$1" >/dev/null 2>&1; then exec "$@"; fi; '
    'if [ -n "${HOME:-}" ] && [ -x "$HOME/.local/bin/$1" ]; then '
    'cmd="$HOME/.local/bin/$1"; shift; exec "$cmd" "$@"; fi; '
    'exec "$@"'
)
RunFn = Callable[..., subprocess.CompletedProcess[str]]
_REAL_SUBPROCESS_RUN = subprocess.run


class RunnerError(RuntimeError):
    """Raised when runner or fleet execution validation, discovery, or locking fails."""


def validate_host(raw: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 253
        or raw.startswith("-")
        or ".." in raw
        or raw.count("@") > 1
        or any(c.isspace() or ord(c) < 32 for c in raw)
    ):
        raise RunnerError(f"invalid SSH host: {raw!r}")
    user, host = raw.split("@", 1) if "@" in raw else (None, raw)
    if (user is not None and not _NAME_RE.fullmatch(user)) or not _HOST_RE.fullmatch(host):
        raise RunnerError(f"invalid SSH host: {raw!r}")
    return raw


def validate_repo(raw: str) -> str:
    if not isinstance(raw, str) or not _REPO_RE.fullmatch(raw) or ".." in raw or raw.split("/", 1)[1] in {".", ".."}:
        raise RunnerError(f"invalid repository slug (expected owner/repo): {raw!r}")
    return raw


def validate_smoke_providers(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return list(SMOKE_PROVIDERS)
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    if not items or any(not isinstance(item, str) for item in items):
        raise RunnerError(f"invalid smoke providers: {raw!r}")
    seen = list(dict.fromkeys(item.strip().lower() for item in items if item.strip()))
    if not seen or any(p not in SMOKE_PROVIDERS for p in seen):
        raise RunnerError(f"unsupported smoke provider(s) in {raw!r}; allowed: {', '.join(SMOKE_PROVIDERS)}")
    return seen


def validate_smoke_timeout(raw: float | int) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise RunnerError(f"invalid smoke timeout: {raw!r}")
    val = float(raw)
    if not math.isfinite(val) or val <= 0 or val > MAX_SMOKE_TIMEOUT:
        raise RunnerError(f"smoke timeout must be between 0 and {int(MAX_SMOKE_TIMEOUT)}s: {raw!r}")
    return val


def _resolve_home(home: Path | None, env: Mapping[str, str] | None) -> Path | None:
    if home is not None or env is not None:
        return home if home is not None else (Path(v) if (v := str(env.get("HOME", "")).strip()) else None)
    try:
        return Path.home()
    except (RuntimeError, OSError) as exc:
        raise RunnerError(f"unable to resolve home directory: {exc}") from exc


def _expand_path(raw: str | Path, *, home: Path | None = None) -> Path:
    if not (text := str(raw).strip()) or any(c in text for c in ("\x00", "\r", "\n")):
        raise RunnerError(f"invalid path: {raw!r}")
    if text != "~" and not text.startswith("~/"):
        return Path(text)
    if (base := home if home is not None else _resolve_home(None, None)) is None:
        raise RunnerError("unable to expand '~' without HOME")
    return base if text == "~" else base / text[2:]


def _venv_lock_path(venv_path: Path) -> Path:
    real_v = Path(os.path.realpath(str(venv_path)))
    if not real_v.name:
        raise OSError(errno.EINVAL, "invalid runner venv path for locking")
    return real_v.parent / f".{real_v.name}.code-mower-upgrade.lock"


@contextmanager
def _venv_upgrade_lock(venv_path: Path, *, timeout_seconds: float) -> Iterator[None]:
    lock_path = _venv_lock_path(venv_path)
    lock_dir, flags, created = lock_path.parent, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), False
    if os.name == "nt":
        with file_locks.exclusive_file_lock(lock_path, timeout_seconds=timeout_seconds):
            yield
        return
    try:
        fd = os.open(lock_path, flags)
    except FileNotFoundError:
        try:
            fd, created = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL, 0o666), True
        except FileExistsError:
            fd = os.open(lock_path, flags)
    with os.fdopen(fd, "r+", encoding="utf-8") as handle:
        if not stat.S_ISREG((st := os.fstat(handle.fileno())).st_mode):
            raise OSError(errno.EINVAL, "lock path is not a regular file")
        if created and st.st_nlink == 1:
            with suppress(AttributeError, OSError):
                ds, cur = os.stat(lock_dir), st.st_mode & 0o777
                os.fchown(handle.fileno(), -1, ds.st_gid) if (ds.st_mode & stat.S_IWGRP and st.st_gid != ds.st_gid) else None
                want = cur | (0o060 if (ds.st_mode & stat.S_IWGRP) else 0) | (0o006 if (ds.st_mode & stat.S_IWOTH) else 0)
                os.fchmod(handle.fileno(), want) if want != cur else None
        with file_locks.exclusive_handle_lock(handle, timeout_seconds=timeout_seconds):
            yield


def _lstat(path: Path, kind: str | None = None) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RunnerError(f"cannot inspect path {path}: {exc}") from exc
    if kind in {"reg", "dir"}:
        check = stat.S_ISREG if kind == "reg" else stat.S_ISDIR
        return st if (not stat.S_ISLNK(st.st_mode) and check(st.st_mode)) else None
    return st


def _load_plist_checked(path: Path) -> tuple[os.stat_result | None, dict[str, Any] | None, str | None]:
    if not (st := _lstat(path, "reg")):
        return None, None, f"unreadable LaunchAgent plist ({path}): not a regular file"
    try:
        pl = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException, xml.parsers.expat.ExpatError, ValueError) as exc:
        return None, None, f"unreadable or malformed LaunchAgent plist ({path}): {exc}"
    if not isinstance(pl, dict):
        return None, None, f"malformed LaunchAgent plist ({path}): top-level object is not a dictionary"
    return st, pl, None


def _load_plist(path: Path) -> tuple[os.stat_result, dict[str, Any]] | None:
    st, pl, _ = _load_plist_checked(path)
    return (st, pl) if (st is not None and pl is not None) else None


def _run_proc(argv: Sequence[str], *, run: RunFn, timeout: float, label: str, env: Mapping[str, str] | None = None, cwd: str | None = None, scrub: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return run(list(argv), shell=False, capture_output=True, text=True, check=False, timeout=timeout, **({"env": env} if env is not None else {}), **({"cwd": cwd} if cwd is not None else {}))
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerError(f"{label} failed: {str(exc).replace(scrub, '[REDACTED]') if scrub else exc}") from exc


def _build_remote_ssh_command(argv: Sequence[str]) -> str:
    if argv and argv[0] == "code-mower":
        return shlex.join(["/bin/sh", "-c", _REMOTE_SSH_EXEC_SH, "sh", *argv])
    return shlex.join(argv)


def _run_ssh_json(host: str, remote_argv: Sequence[str], *, run: RunFn, extras: Mapping[str, str | Path | None] | None = None, timeout: float = SSH_TIMEOUT) -> dict[str, Any]:
    validated, argv = validate_host(host), list(remote_argv)
    for flag, val in ((f, str(v)) for f, v in (extras or {}).items() if v is not None):
        if not val.strip() or any(c in val for c in ("\x00", "\r", "\n")):
            raise RunnerError(f"invalid {flag}: {val!r}")
        argv.extend([flag, val])
    proc = _run_proc(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", validated, _build_remote_ssh_command(argv)], run=run, timeout=timeout, label=f"SSH command to {validated}")
    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        if proc.returncode == 0:
            return {**payload, "host": validated}
        if payload.get("ok") is False or payload.get("error"):
            return {**payload, "ok": False, "host": validated}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RunnerError(f"SSH command to {validated} failed: {detail[-1] if detail else f'exit code {proc.returncode}'}")
    raise RunnerError(f"invalid JSON returned from SSH host {validated}")


def _env_stat_sig(st: os.stat_result | None) -> tuple[int, int, int, int, int] | None:
    return None if st is None else (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_safe_dir(path: Path, label: str, *, parent_fd: int | None = None, entry_name: str | None = None) -> int:
    target: Path | str = entry_name if (parent_fd is not None and entry_name is not None) else path
    try: st = os.lstat(target, dir_fd=parent_fd) if parent_fd is not None else _lstat(path)  # noqa: E701
    except FileNotFoundError: st = None  # noqa: E701
    except OSError as exc: raise RunnerError(f"cannot inspect {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    if st is None: raise RunnerError(f"{label} not found: {path}")  # noqa: E701
    if stat.S_ISLNK(st.st_mode): raise RunnerError(f"refusing to use symlinked {label}: {path}")  # noqa: E701
    if not stat.S_ISDIR(st.st_mode): raise RunnerError(f"{label} is not a directory: {path}")  # noqa: E701
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try: dir_fd = os.open(target, flags, dir_fd=parent_fd) if parent_fd is not None else os.open(path, flags)  # noqa: E701
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}: raise RunnerError(f"refusing to use symlinked {label}: {path}") from exc  # noqa: E701
        raise RunnerError(f"cannot open {label} {path}: {exc.strerror or exc}") from exc
    try:
        dst, euid = os.fstat(dir_fd), (os.geteuid() if hasattr(os, "geteuid") else os.getuid())
        if not stat.S_ISDIR(dst.st_mode): raise RunnerError(f"{label} is not a directory: {path}")  # noqa: E701
        if dst.st_uid != euid or (dst.st_mode & 0o022) != 0: raise RunnerError(f"{label} {path} has unsafe ownership or group/world-writable permissions")  # noqa: E701
        return dir_fd
    except BaseException:
        with suppress(OSError): os.close(dir_fd)  # noqa: E701
        raise


def _read_regular_env_bytes(path: Path, label: str, *, mode_policy: str, dir_fd: int | None = None) -> tuple[bytes, int | None, tuple[int, int, int, int, int]]:
    target: Path | str = path.name if dir_fd is not None else path
    try: st = os.lstat(target, dir_fd=dir_fd) if dir_fd is not None else _lstat(path)  # noqa: E701
    except FileNotFoundError: st = None  # noqa: E701
    except OSError as exc: raise RunnerError(f"cannot inspect {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    if st is None: raise RunnerError(f"{label} not found: {path}")  # noqa: E701
    if stat.S_ISLNK(st.st_mode): raise RunnerError(f"refusing to read symlinked {label}: {path}")  # noqa: E701
    if not stat.S_ISREG(st.st_mode): raise RunnerError(f"{label} is not a regular file: {path}")  # noqa: E701
    o_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try: fd = os.open(target, o_flags, dir_fd=dir_fd) if dir_fd is not None else os.open(path, o_flags)  # noqa: E701
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}: raise RunnerError(f"refusing to read symlinked {label}: {path}") from exc  # noqa: E701
        if exc.errno == errno.ENOENT: raise RunnerError(f"{label} not found: {path}") from exc  # noqa: E701
        raise RunnerError(f"cannot open {label} {path}: {exc.strerror or exc}") from exc
    mode: int | None = None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode): raise RunnerError(f"{label} is not a regular file: {path}")  # noqa: E701
        if fst.st_size > MAX_ENV_FILE_BYTES: raise RunnerError(f"{label} {path} exceeds maximum size ({MAX_ENV_FILE_BYTES} bytes)")  # noqa: E701
        if os.name == "posix":
            euid, mode = (os.geteuid() if hasattr(os, "geteuid") else os.getuid()), stat.S_IMODE(fst.st_mode)
            if fst.st_uid != euid: raise RunnerError(f"{label} {path} is not owned by current user")  # noqa: E701
            if mode_policy == "0600" and ((mode & 0o077) != 0 or mode not in {0o600, 0o400}): raise RunnerError(f"{label} {path} has unsafe permissions {mode:04o} (expected 0600); run: chmod 600 {shlex.quote(str(path))}")  # noqa: E701
            if mode_policy == "private" and (mode & 0o022) != 0: raise RunnerError(f"{label} {path} has group/world-writable permissions {mode:04o}")  # noqa: E701
        sig = (fst.st_dev, fst.st_ino, fst.st_size, fst.st_mtime_ns, fst.st_ctime_ns)
        with os.fdopen(fd, "rb") as fh:
            fd = -1; raw = fh.read(MAX_ENV_FILE_BYTES + 1)  # noqa: E702
    except OSError as exc: raise RunnerError(f"cannot read {label} {path}: {exc.strerror or exc}") from exc  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701
    if len(raw) > MAX_ENV_FILE_BYTES: raise RunnerError(f"{label} {path} exceeds maximum size ({MAX_ENV_FILE_BYTES} bytes)")  # noqa: E701
    return raw, mode, sig


def _decode_env_text(raw: bytes, label: str) -> str:
    if b"\x00" in raw or b"\r" in raw: raise RunnerError(f"{label}: contains forbidden NUL or CR character")  # noqa: E701
    try: return raw.decode("utf-8")  # noqa: E701
    except UnicodeDecodeError as exc: raise RunnerError(f"{label}: is not valid UTF-8") from exc  # noqa: E701


def _parse_strict_shared_env(raw: bytes, label: str) -> dict[str, str]:
    text, parsed = _decode_env_text(raw, label), {}
    for lineno, line in enumerate(text.split("\n"), start=1):
        if any(c in _UNICODE_LINE_SEPS for c in line): raise RunnerError(f"{label}:{lineno}: contains forbidden multiline separator")  # noqa: E701
        if not (s := line.strip()) or s.startswith("#"): continue  # noqa: E701
        if "=" not in line: raise RunnerError(f"{label}:{lineno}: malformed line (missing '=')")  # noqa: E701
        key, raw_val = line.split("=", 1)
        if not _STRICT_ENV_KEY_RE.fullmatch(key): raise RunnerError(f"{label}:{lineno}: invalid env key (must match ^[A-Z_][A-Z0-9_]*$)")  # noqa: E701
        if key in parsed: raise RunnerError(f"{label}:{lineno}: duplicate env key {key}")  # noqa: E701
        if any(ord(c) < 32 or ord(c) == 127 for c in raw_val): raise RunnerError(f"{label}:{lineno}: forbidden control character in value for {key}")  # noqa: E701
        if raw_val.startswith(('"', "'")):
            q = raw_val[0]
            if len(raw_val) < 2 or raw_val[-1] != q or q in raw_val[1:-1] or (q == '"' and "\\" in raw_val[1:-1]):
                raise RunnerError(f"{label}:{lineno}: malformed or unbalanced quotes in value for {key}")
            val = raw_val[1:-1]
        elif raw_val.endswith(('"', "'")): raise RunnerError(f"{label}:{lineno}: unbalanced trailing quote in value for {key}")  # noqa: E701
        else: val = raw_val  # noqa: E701
        parsed[key] = val
    if not parsed: raise RunnerError(f"{label}: shared env source contains no entries")  # noqa: E701
    return parsed


@contextmanager
def _runner_env_lock(r_dir: Path, *, dir_fd: int | None = None) -> Iterator[None]:
    lock_name = ".env.code-mower-sync.lock"
    if os.name == "nt":
        try:
            with file_locks.exclusive_file_lock(r_dir / lock_name, timeout_seconds=10.0): yield  # noqa: E701
        except (file_locks.FileLockError, OSError) as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc}") from exc  # noqa: E701
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try: fd = os.open(lock_name, flags, 0o600, dir_fd=dir_fd) if dir_fd is not None else os.open(r_dir / lock_name, flags, 0o600)  # noqa: E701
    except OSError as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc.strerror or exc}") from exc  # noqa: E701
    try:
        with os.fdopen(fd, "r+", encoding="utf-8") as handle:
            fd = -1
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode): raise RunnerError(f"runner env lock path is not a regular file: {r_dir / lock_name}")  # noqa: E701
            os.fchmod(handle.fileno(), 0o600)
            with file_locks.exclusive_handle_lock(handle, timeout_seconds=10.0): yield  # noqa: E701
    except (file_locks.FileLockError, OSError) as exc: raise RunnerError(f"unable to lock runner env in {r_dir}: {exc}") from exc  # noqa: E701
    finally:
        if fd >= 0:
            with suppress(OSError): os.close(fd)  # noqa: E701


def _atomic_write_secret_env(path: Path, data: bytes, *, expected_sig: tuple[int, int, int, int, int] | None, dir_fd: int | None = None) -> None:
    own_dir_fd = False
    if dir_fd is None:
        if os.name == "posix":
            dir_fd, own_dir_fd = _open_safe_dir(path.parent, "runner directory"), True
        elif (p_st := _lstat(path.parent)) is None or stat.S_ISLNK(p_st.st_mode) or not stat.S_ISDIR(p_st.st_mode):
            raise RunnerError(f"refusing to write runner .env into non-directory or symlinked parent: {path.parent}")
    flags, fd, tmp_name = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), None, None
    try:
        with _runner_env_lock(path.parent, dir_fd=dir_fd):
            for _ in range(8):
                cand_name = f".{path.name}.tmp.{secrets.token_hex(8)}"
                try: fd, tmp_name = (os.open(cand_name, flags, 0o600, dir_fd=dir_fd) if dir_fd is not None else os.open(path.parent / cand_name, flags, 0o600)), cand_name; break  # noqa: E701, E702
                except FileExistsError: continue  # noqa: E701
            if fd is None or tmp_name is None: raise RunnerError(f"failed to allocate temporary file for {path}")  # noqa: E701
            if os.name == "posix": os.fchmod(fd, 0o600)  # noqa: E701
            with os.fdopen(fd, "wb") as fh:
                fd = None; fh.write(data); fh.flush(); os.fsync(fh.fileno())  # noqa: E702
            try: now_st = os.lstat(path.name, dir_fd=dir_fd) if dir_fd is not None else _lstat(path)  # noqa: E701
            except FileNotFoundError: now_st = None  # noqa: E701
            if now_st is not None and (stat.S_ISLNK(now_st.st_mode) or not stat.S_ISREG(now_st.st_mode)): raise RunnerError(f"refusing to overwrite non-regular or symlinked runner .env: {path}")  # noqa: E701
            if _env_stat_sig(now_st) != expected_sig: raise RunnerError(f"concurrent modification detected for {path}; re-run sync-env")  # noqa: E701
            if dir_fd is not None: os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)  # noqa: E701
            else: os.replace(path.parent / tmp_name, path)  # noqa: E701
            tmp_name = None
            if dir_fd is not None:
                with suppress(OSError): os.fsync(dir_fd)  # noqa: E701
                fst = os.lstat(path.name, dir_fd=dir_fd)
                if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode) or stat.S_IMODE(fst.st_mode) != 0o600: raise RunnerError(f"post-write permission verification failed for {path} (expected regular file mode 0600)")  # noqa: E701
    except (RunnerError, OSError) as exc:
        if fd is not None:
            with suppress(OSError): os.close(fd)  # noqa: E701
        if tmp_name is not None:
            with suppress(OSError): os.unlink(tmp_name, dir_fd=dir_fd) if dir_fd is not None else os.unlink(path.parent / tmp_name)  # noqa: E701
        if isinstance(exc, RunnerError): raise  # noqa: E701
        raise RunnerError(f"failed to write {path}: {exc.strerror or exc}") from exc
    finally:
        if own_dir_fd and dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701


def _venv_has_dist_info(venv_path: Path | None, py_bin: Path | None = None) -> bool:
    root = py_bin.parent.parent if py_bin is not None else venv_path
    if root is None:
        return True
    py_glob = f"python{m.group(1)}" if (py_bin is not None and (m := re.fullmatch(r"python(\d+\.\d+)", py_bin.name))) else "python*"
    sites, names = (f"lib*/{py_glob}/site-packages", f"lib*/{py_glob}/dist-packages", "Lib/site-packages", "lib*/pypy*/site-packages"), ("code_mower", "code[_-]mower-[0-9]*.dist-info", "code[_-]mower.egg-info", "code[_-]mower-[0-9]*.egg-info", "code[_-]mower.egg-link", "__editable__.code[_-]mower-[0-9]*.pth")
    try:
        return not (root / "pyvenv.cfg").is_file() or any(True for s in sites for n in names for _ in root.glob(f"{s}/{n}"))
    except OSError:
        return True


def _probe_python_version_checked(py_bin: Path, *, run: RunFn | None = None, env: Mapping[str, str] | None = None, timeout: float = VERIFY_TIMEOUT, venv_path: Path | None = None) -> tuple[str | None, bool]:
    from .self_update import VERSION_TOKEN_RE, validate_version

    try:
        proc = (subprocess.run if run is None else run)([str(py_bin), "-P", "-m", "code_mower.cli", "--version"], shell=False, capture_output=True, text=True, check=False, timeout=timeout, env={k: v for k, v in (os.environ if env is None else env).items() if k != "PYTHONPATH"})
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return None, False
    if proc.returncode == 0:
        if (m := VERSION_TOKEN_RE.search(proc.stdout or "")):
            with suppress(ValueError):
                return validate_version(m.group(1)), True
        return None, False
    return None, bool(re.search(r"No module named ['\"]code_mower['\"]", f"{proc.stderr or ''}\n{proc.stdout or ''}") and not _venv_has_dist_info(venv_path, py_bin))


def _probe_python_version(py_bin: Path, *, run: RunFn | None = None, env: Mapping[str, str] | None = None, timeout: float = VERIFY_TIMEOUT) -> str | None:
    return _probe_python_version_checked(py_bin, run=run, env=env, timeout=timeout)[0]


def _is_auth_error_text(text: str) -> bool:
    return bool(text and _AUTH_ERROR_RE.search(text))


def _codex_stdout_is_ok(stdout: str) -> bool:
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    return bool(lines) and lines[-1].rstrip(".!").lower() == "ok"


def _run_isolated_subprocess(argv: Sequence[str], *, timeout: float, env: Mapping[str, str], cwd: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(list(argv), shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=dict(env), cwd=cwd, start_new_session=(os.name == "posix"))
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        if os.name == "posix":
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        with suppress(OSError, subprocess.SubprocessError):
            proc.communicate(timeout=5)
        raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def _exec_smoke_cmd(provider: str, argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str], cwd: str, started: float, isolated_home: str, timeout_label: float, version: str | None = None) -> tuple[subprocess.CompletedProcess[str] | None, dict[str, Any] | None]:
    try:
        proc = _run_isolated_subprocess(argv, timeout=timeout, env=env, cwd=cwd) if run is _REAL_SUBPROCESS_RUN else run(list(argv), shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout, env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL)
        return proc, None
    except subprocess.TimeoutExpired: return None, _smoke_result(provider, "timeout", f"{provider} smoke probe timed out after {timeout_label:g}s", started, isolated_home=isolated_home, version=version)  # noqa: E701
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT: return None, _smoke_result(provider, "binary_missing", f"{provider} binary not found on PATH", started, isolated_home=isolated_home, version=version)  # noqa: E701
        return None, _smoke_result(provider, "error", f"{provider} smoke probe failed to launch", started, isolated_home=isolated_home, version=version)
    except subprocess.SubprocessError: return None, _smoke_result(provider, "error", f"{provider} smoke probe subprocess failed", started, isolated_home=isolated_home, version=version)  # noqa: E701


def _smoke_result(provider: str, status: str, detail: str, started: float, *, isolated_home: str, exit_code: int | None = None, version: str | None = None) -> dict[str, Any]:
    return {"provider": provider, "ok": status == "ok", "status": status, "detail": detail, "duration_ms": max(0, int((time.monotonic() - started) * 1000)), "isolated_home": isolated_home, **({"version": version} if version else {}), **({"exit_code": exit_code} if exit_code is not None else {})}


def _run_with_smoke_tmp(provider: str, fn: Callable[[Path, float], dict[str, Any]]) -> dict[str, Any]:
    started = time.monotonic()
    try: tmp_root = Path(tempfile.mkdtemp(prefix=f"code-mower-smoke-{provider}-"))  # noqa: E701
    except OSError: return _smoke_result(provider, "error", f"{provider} isolated temp directory creation failed", started, isolated_home="ephemeral")  # noqa: E701
    cleanup_err, res = False, None
    try:
        try:
            if os.name == "posix": os.chmod(tmp_root, 0o700)  # noqa: E701
        except OSError: res = _smoke_result(provider, "error", f"{provider} isolated temp directory creation failed", started, isolated_home="ephemeral")  # noqa: E701
        else: res = fn(tmp_root, started)  # noqa: E701
    finally:
        try: cleanup_ephemeral_audit_home(tmp_root)  # noqa: E701
        except OSError: cleanup_err = True  # noqa: E701
    if res is None: return _smoke_result(provider, "error", f"{provider} smoke probe failed", started, isolated_home="ephemeral")  # noqa: E701
    if cleanup_err:
        if res.get("ok"): return _smoke_result(provider, "error", f"{provider} isolated temp directory cleanup failed", started, isolated_home=str(res.get("isolated_home") or "ephemeral"))  # noqa: E701
        return {**res, "ok": False, "cleanup_failed": True, "detail": f"{res['detail']}; isolated temp directory cleanup failed"}
    return res


def _smoke_allowlisted_env(env_map: Mapping[str, str], provider: str) -> dict[str, str]:
    allowed = _SMOKE_BASE_ENV_KEYS | _SMOKE_PROVIDER_ENV_KEYS[provider]
    return {k: v for k, v in env_map.items() if k in allowed}


def _smoke_check_claude(env_map: Mapping[str, str], *, run: RunFn, timeout: float) -> dict[str, Any]:
    def _body(tmp_root: Path, started: float) -> dict[str, Any]:
        try: child_env, _ = isolated_claude_cli_env(tmp_root, _smoke_allowlisted_env(env_map, "claude"))  # noqa: E701
        except (ValueError, OSError): return _smoke_result("claude", "error", "claude isolated environment setup failed", started, isolated_home="ephemeral")  # noqa: E701
        home_mode = "ephemeral" if os.path.realpath(child_env.get("HOME", "")) == os.path.realpath(str(tmp_root.resolve() / "home")) else "macos_keychain_fallback"
        proc, err_res = _exec_smoke_cmd("claude", _CLAUDE_SMOKE_ARGV, run=run, timeout=timeout, env=child_env, cwd=child_env["TMPDIR"], started=started, isolated_home=home_mode, timeout_label=timeout)
        if err_res is not None or proc is None: return err_res or _smoke_result("claude", "error", "claude smoke probe failed", started, isolated_home=home_mode)  # noqa: E701
        probe_status, reason, detail = evaluate_json_probe(_CLAUDE_SMOKE_PROBE_CFG, proc.stdout or "", returncode=proc.returncode)
        if probe_status == STATUS_PASS: return _smoke_result("claude", "ok", "claude isolated smoke probe succeeded", started, isolated_home=home_mode, exit_code=0)  # noqa: E701
        if detail.get("auth_error_detected") or _is_auth_error_text(f"{proc.stdout or ''}\n{proc.stderr or ''}"):
            return _smoke_result("claude", "auth_error", f"claude authentication or keychain failure (exit {proc.returncode})", started, isolated_home=home_mode, exit_code=proc.returncode)
        return _smoke_result("claude", "error", f"claude smoke probe failed: {reason}", started, isolated_home=home_mode, exit_code=proc.returncode)

    return _run_with_smoke_tmp("claude", _body)


def _smoke_check_codex(env_map: Mapping[str, str], *, run: RunFn, timeout: float, source_home: Path | None) -> dict[str, Any]:
    def _body(tmp_root: Path, started: float) -> dict[str, Any]:
        deadline = started + timeout
        try: isolated_env = prepare_ephemeral_audit_home(tmp_root, provider="codex", source_home=source_home)  # noqa: E701
        except (ValueError, OSError): return _smoke_result("codex", "error", "codex isolated environment setup failed", started, isolated_home="ephemeral")  # noqa: E701
        child_env = {**_smoke_allowlisted_env(env_map, "codex"), **isolated_env}
        cwd, ver_timeout = child_env["TMPDIR"], min(10.0, timeout)
        ver_proc, err_res = _exec_smoke_cmd("codex", ["codex", "--version"], run=run, timeout=ver_timeout, env=child_env, cwd=cwd, started=started, isolated_home="ephemeral", timeout_label=ver_timeout)
        if err_res is not None or ver_proc is None: return err_res or _smoke_result("codex", "error", "codex --version failed", started, isolated_home="ephemeral")  # noqa: E701
        if ver_proc.returncode != 0:
            if _is_auth_error_text(f"{ver_proc.stdout or ''}\n{ver_proc.stderr or ''}"): return _smoke_result("codex", "auth_error", f"codex authentication failure (exit {ver_proc.returncode})", started, isolated_home="ephemeral", exit_code=ver_proc.returncode)  # noqa: E701
            return _smoke_result("codex", "error", f"codex --version failed (exit {ver_proc.returncode})", started, isolated_home="ephemeral", exit_code=ver_proc.returncode)
        cli_version = m.group(1) if (m := _CLI_VERSION_RE.search(ver_proc.stdout or "")) else None
        if (rem := deadline - time.monotonic()) <= 0: return _smoke_result("codex", "timeout", f"codex smoke probe timed out after {timeout:g}s", started, isolated_home="ephemeral", version=cli_version)  # noqa: E701
        proc, err_res = _exec_smoke_cmd("codex", _CODEX_SMOKE_ARGV, run=run, timeout=rem, env=child_env, cwd=cwd, started=started, isolated_home="ephemeral", timeout_label=timeout, version=cli_version)
        if err_res is not None or proc is None: return err_res or _smoke_result("codex", "error", "codex smoke probe failed", started, isolated_home="ephemeral", version=cli_version)  # noqa: E701
        if proc.returncode == 0 and _codex_stdout_is_ok(proc.stdout or ""): return _smoke_result("codex", "ok", f"codex isolated smoke probe succeeded{f' (v{cli_version})' if cli_version else ''}", started, isolated_home="ephemeral", exit_code=0, version=cli_version)  # noqa: E701
        if _is_auth_error_text(f"{proc.stdout or ''}\n{proc.stderr or ''}"): return _smoke_result("codex", "auth_error", f"codex authentication failure (exit {proc.returncode})", started, isolated_home="ephemeral", exit_code=proc.returncode, version=cli_version)  # noqa: E701
        return _smoke_result("codex", "error", "codex smoke probe response did not match expected sentinel" if proc.returncode == 0 else f"codex smoke probe failed (exit {proc.returncode})", started, isolated_home="ephemeral", exit_code=proc.returncode, version=cli_version)

    return _run_with_smoke_tmp("codex", _body)


def _validate_remote_smoke_payload(payload: dict[str, Any], expected_providers: Sequence[str], host: str) -> dict[str, Any]:
    if payload.get("action") != "smoke" or not isinstance(payload.get("ok"), bool):
        raise RunnerError(f"remote smoke response from {host} has unexpected action or ok status")
    if payload.get("ok") is False and payload.get("status") == "error" and isinstance(payload.get("error"), str) and payload["error"]:
        return payload
    checks, summary = payload.get("checks"), payload.get("summary")
    if not isinstance(checks, list) or (summary is not None and not isinstance(summary, Mapping)):
        raise RunnerError(f"remote smoke response from {host} is malformed")
    seen_providers: set[str] = set()
    for item in checks:
        if not isinstance(item, Mapping) or not isinstance(p := item.get("provider"), str) or not isinstance(item.get("status"), str) or not isinstance(item.get("ok"), bool):
            raise RunnerError(f"remote smoke response from {host} has malformed check entries")
        seen_providers.add(p)
    if payload.get("ok") is True and (
        payload.get("status") not in {"ok", None}
        or payload.get("error")
        or seen_providers != set(expected_providers)
        or any(c["ok"] is not True or c["status"] != "ok" for c in checks)
        or (summary is not None and (summary.get("total") != len(checks) or summary.get("passed") != len(checks) or summary.get("failed") != 0))
    ):
        raise RunnerError(f"remote smoke response from {host} reported ok with incomplete or contradictory results ({', '.join(expected_providers)})")
    return payload


def run_provider_smoke(*, host: str | None = None, providers: str | Sequence[str] | None = None, timeout: float = DEFAULT_SMOKE_TIMEOUT, home: Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    valid_providers, valid_timeout, runner = validate_smoke_providers(providers), validate_smoke_timeout(timeout), (subprocess.run if run is None else run)
    if host is not None:
        ssh_timeout = max(90.0, SSH_TIMEOUT + VERIFY_TIMEOUT + len(valid_providers) * valid_timeout + 30.0)
        payload = _run_ssh_json(host, ["code-mower", "worker", "smoke", "--json", "--lanes", ",".join(valid_providers), "--timeout", f"{valid_timeout:g}"], run=runner, timeout=ssh_timeout)
        return _validate_remote_smoke_payload(payload, valid_providers, payload["host"])
    env_map, base_home = (os.environ if env is None else env), _resolve_home(home, env)
    checks = [_smoke_check_claude(env_map, run=runner, timeout=valid_timeout) if p == "claude" else _smoke_check_codex(env_map, run=runner, timeout=valid_timeout, source_home=base_home) for p in valid_providers]
    passed = sum(1 for c in checks if c.get("ok") is True)
    all_ok = passed == len(checks)
    return {"schema_version": SMOKE_SCHEMA_VERSION, "action": "smoke", "ok": all_ok, "status": "ok" if all_ok else "failed", "host": "local", "providers": valid_providers, "checks": checks, "summary": {"total": len(checks), "passed": passed, "failed": len(checks) - passed}}
