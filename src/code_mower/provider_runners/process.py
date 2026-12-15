"""Shared subprocess environment helpers for provider-runner wrappers."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Iterable, Mapping, Sequence


DEFAULT_HOME_ENV_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
MAX_EPHEMERAL_AUTH_FILE_BYTES = 512 * 1024
EPHEMERAL_AUTH_RELPATHS: dict[str, tuple[str, ...]] = {
    "antigravity": (".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/antigravity/oauth_creds.json", ".gemini/antigravity/google_accounts.json", ".gemini/antigravity-cli/oauth_creds.json", ".gemini/antigravity-cli/google_accounts.json"),
    "gemini": (".gemini/oauth_creds.json", ".gemini/google_accounts.json"),
    "claude": (".claude/.credentials.json",),
    "codex": (".codex/auth.json",),
}
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_DEST_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _validate_auth_relpath(relpath: str) -> tuple[str, ...]:
    if not isinstance(relpath, str) or not relpath or any(c in relpath for c in ("\x00", "\\", ":")) or relpath.startswith("/"):
        raise ValueError(f"Unsafe auth relpath: {relpath!r}")
    parts = tuple(relpath.split("/"))
    if any(part in {"", ".", ".."} for part in parts) or "/".join(parts) != relpath:
        raise ValueError(f"Auth relpath must be a normalized relative path: {relpath!r}")
    return parts


def _ensure_private_dirs(root_fd: int, parts: Sequence[str], *, exist_ok: bool = True) -> list[int]:
    opened: list[int] = []
    cur_fd = root_fd
    try:
        for name in parts:
            try:
                os.mkdir(name, 0o700, dir_fd=cur_fd)
            except FileExistsError as exc:
                if not exist_ok:
                    raise ValueError(f"Ephemeral directory already exists: {name!r}") from exc
            try:
                nxt_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError as exc:
                raise ValueError(f"Refusing symlink or non-directory path segment: {name!r}") from exc
            opened.append(nxt_fd)
            if not stat.S_ISDIR(os.fstat(nxt_fd).st_mode):
                raise ValueError(f"Expected directory at path segment: {name!r}")
            os.fchmod(nxt_fd, 0o700)
            cur_fd = nxt_fd
        return opened
    except Exception:
        for fd in reversed(opened):
            os.close(fd)
        raise


def _cleanup_private_tree(path: Path) -> None:
    if not path.exists() or path.is_symlink():
        return
    def _onexc(func: object, target: str, _exc: BaseException) -> None:
        try:
            os.chmod(os.path.dirname(target), 0o700)
            os.chmod(target, 0o700)
        except OSError:
            return
        if callable(func):
            func(target)
    shutil.rmtree(path, onexc=_onexc)


def _copy_allowlisted_auth_file(source_root_fd: int, dest_home_fd: int, parts: tuple[str, ...], *, max_bytes: int = MAX_EPHEMERAL_AUTH_FILE_BYTES) -> bool:
    rel = "/".join(parts)
    src_opened: list[int] = []
    cur_src_fd = source_root_fd
    try:
        for part in parts[:-1]:
            try:
                cur_src_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_src_fd)
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise ValueError(f"Refusing unsafe or unreadable auth parent for {rel!r}") from exc
            src_opened.append(cur_src_fd)
        try:
            src_fd = os.open(parts[-1], _FILE_OPEN_FLAGS, dir_fd=cur_src_fd)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ValueError(f"Refusing symlink or unreadable auth file {rel!r}") from exc
        try:
            st = os.fstat(src_fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Auth file is not a regular file: {rel!r}")
            if st.st_size > max_bytes:
                raise ValueError(f"Auth file exceeds {max_bytes} bytes: {rel!r}")
        except Exception:
            os.close(src_fd)
            raise
        with os.fdopen(src_fd, "rb") as src_handle:
            data = src_handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Auth file exceeds {max_bytes} bytes: {rel!r}")
    finally:
        for fd in reversed(src_opened):
            os.close(fd)

    dest_opened = _ensure_private_dirs(dest_home_fd, parts[:-1])
    try:
        dest_dir_fd = dest_opened[-1] if dest_opened else dest_home_fd
        try:
            dest_fd = os.open(parts[-1], _DEST_CREATE_FLAGS, 0o600, dir_fd=dest_dir_fd)
        except OSError as exc:
            raise ValueError(f"Refusing to overwrite or follow link at {rel!r}") from exc
        with os.fdopen(dest_fd, "wb") as dest_handle:
            dest_handle.write(data)
            dest_handle.flush()
            os.fchmod(dest_handle.fileno(), 0o400)
    finally:
        for fd in reversed(dest_opened):
            os.close(fd)
    return True


def prepare_ephemeral_audit_home(
    base_dir: Path, *, provider: str, source_home: Path | None = None, auth_relpaths: Sequence[str] | None = None,
) -> dict[str, str]:
    """Create an isolated ephemeral HOME/TMPDIR seeded only with allowlisted read-only auth files."""
    if not isinstance(provider, str) or not (provider_key := provider.strip().lower()):
        raise ValueError(f"Provider name must be a non-empty string: {provider!r}")
    if auth_relpaths is None:
        if provider_key not in EPHEMERAL_AUTH_RELPATHS:
            raise ValueError(f"Unknown provider for ephemeral audit home: {provider!r}")
        raw_relpaths: Sequence[str] = EPHEMERAL_AUTH_RELPATHS[provider_key]
    elif isinstance(auth_relpaths, (str, bytes)):
        raise ValueError("auth_relpaths must be a sequence of relative path strings, not a string")
    else:
        raw_relpaths = auth_relpaths
    validated_parts = tuple(dict.fromkeys(_validate_auth_relpath(rel) for rel in raw_relpaths))

    base_path = Path(base_dir)
    if base_path.is_symlink() or (base_path.exists() and not base_path.is_dir()):
        raise ValueError(f"Ephemeral base directory must be a real directory: {base_dir}")
    base_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    base_root = base_path.resolve()
    base_fd = os.open(base_root, _DIR_OPEN_FLAGS)
    base_st = os.fstat(base_fd)
    if base_st.st_uid != os.getuid() or (base_st.st_mode & 0o022) != 0:
        os.close(base_fd)
        raise ValueError(f"Ephemeral base directory must be user-owned and not group/world-writable: {base_dir}")
    home_dir, tmp_dir = base_root / "home", base_root / "tmp"
    home_fd: int | None = None
    created_home = created_tmp = False
    try:
        home_fd = _ensure_private_dirs(base_fd, ("home",), exist_ok=False)[0]
        created_home = True
        os.close(_ensure_private_dirs(base_fd, ("tmp",), exist_ok=False)[0])
        created_tmp = True
        for xdg_parts in ((".config",), (".cache",), (".local", "state")):
            for fd in reversed(_ensure_private_dirs(home_fd, xdg_parts)):
                os.close(fd)
        if source_home is not None and validated_parts:
            source_path = Path(source_home)
            if source_path.is_symlink():
                raise ValueError(f"Source home must not be a symlink: {source_home}")
            if source_path.exists():
                try:
                    source_fd = os.open(source_path.resolve(), _DIR_OPEN_FLAGS)
                except OSError as exc:
                    raise ValueError(f"Source home is not a readable directory: {source_home}") from exc
                try:
                    for parts in validated_parts:
                        _copy_allowlisted_auth_file(source_fd, home_fd, parts)
                finally:
                    os.close(source_fd)
    except Exception:
        if home_fd is not None:
            os.close(home_fd)
            home_fd = None
        if created_home:
            _cleanup_private_tree(home_dir)
        if created_tmp:
            _cleanup_private_tree(tmp_dir)
        raise
    finally:
        if home_fd is not None:
            os.close(home_fd)
        os.close(base_fd)

    return {"HOME": str(home_dir), "XDG_CONFIG_HOME": str(home_dir / ".config"), "XDG_CACHE_HOME": str(home_dir / ".cache"), "XDG_STATE_HOME": str(home_dir / ".local" / "state"), "TMPDIR": str(tmp_dir), "TEMP": str(tmp_dir), "TMP": str(tmp_dir)}


def _stringify_env_value(value: object) -> str:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def build_allowlisted_child_env(
    allowlist: Iterable[str],
    *,
    exclude_env: Iterable[str] = (),
    extra_env: Mapping[str, object | None] | None = None,
    home_env: Mapping[str, object] | None = None,
    preserve_ambient_home: bool = False,
    ambient_home_keys: Iterable[str] = DEFAULT_HOME_ENV_KEYS,
) -> dict[str, str]:
    """Build a minimal child environment for provider subprocesses.

    ``allowlist`` controls which ambient variables are copied. ``exclude_env``
    lets a caller suppress allowlisted values for negative-path tests. Provider
    wrappers can pass ``home_env`` for deterministic isolated HOME/XDG paths, or
    set ``preserve_ambient_home`` to copy selected home/config variables from
    the ambient process instead. ``extra_env`` is applied last and ignores
    ``None`` values, so explicit provider keys can override ambient values.
    """

    excluded = set(exclude_env)
    child_env = {
        key: value
        for key in allowlist
        if key not in excluded and (value := os.environ.get(key))
    }
    if preserve_ambient_home:
        for key in ambient_home_keys:
            if key not in excluded and (value := os.environ.get(key)):
                child_env[key] = value
    elif home_env:
        for key, value in home_env.items():
            if key not in excluded:
                child_env[key] = _stringify_env_value(value)

    if extra_env:
        for key, value in extra_env.items():
            if value is not None:
                child_env[key] = _stringify_env_value(value)

    return child_env
