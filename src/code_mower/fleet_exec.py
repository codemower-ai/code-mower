"""Shared host/repo/smoke validation, path expansion, and venv lock helpers."""

from __future__ import annotations

import errno
import math
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from . import file_locks

SSH_TIMEOUT, VERIFY_TIMEOUT = 30.0, 15.0
MAX_LOCAL_UPGRADE_SECONDS = 600.0
REMOTE_UPGRADE_SSH_TIMEOUT = MAX_LOCAL_UPGRADE_SECONDS + SSH_TIMEOUT + 60.0
SMOKE_PROVIDERS = ("claude", "codex")
DEFAULT_SMOKE_TIMEOUT, MAX_SMOKE_TIMEOUT = 60.0, 120.0
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}\Z")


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
