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


def _is_posix() -> bool: return os.name != "nt"
def _supports_dir_fd() -> bool: return os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
def _is_link_or_junction(path: Path) -> bool: return path.is_symlink() or path.is_junction()
def _close_all(fds: Sequence[int]) -> None:
    for fd in reversed(fds):
        os.close(fd)
def _check_base_dir_stat(st: os.stat_result, base_dir: Path) -> None:
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Ephemeral base directory must be a real directory: {base_dir}")
    if _is_posix() and ((hasattr(os, "getuid") and st.st_uid != os.getuid()) or (st.st_mode & 0o022) != 0):
        raise ValueError(f"Ephemeral base directory must be user-owned and not group/world-writable: {base_dir}")
def _read_bounded_auth_fd(src_fd: int, rel: str, max_bytes: int = MAX_EPHEMERAL_AUTH_FILE_BYTES) -> bytes:
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise ValueError(f"Auth file is non-regular or exceeds {max_bytes} bytes: {rel!r}")
    except Exception:
        os.close(src_fd)
        raise
    with os.fdopen(src_fd, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Auth file exceeds {max_bytes} bytes: {rel!r}")
    return data
def _write_readonly_auth_fd(dest_fd: int, data: bytes, dest_path: Path | None = None) -> None:
    use_fchmod = _is_posix() and hasattr(os, "fchmod")
    with os.fdopen(dest_fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        if use_fchmod:
            os.fchmod(handle.fileno(), 0o400)
    if not use_fchmod and dest_path is not None:
        os.chmod(dest_path, 0o400)


def _ensure_private_dirs(root: Path, parts: Sequence[str], *, root_fd: int | None = None, exist_ok: bool = True) -> list[int]:
    opened: list[int] = []
    cur_fd, cur_path = root_fd, root
    try:
        for name in parts:
            cur_path = cur_path / name
            try:
                os.mkdir(name, 0o700, dir_fd=cur_fd) if cur_fd is not None else os.mkdir(cur_path, 0o700)
            except FileExistsError as exc:
                if not exist_ok:
                    raise ValueError(f"Ephemeral directory already exists: {name!r}") from exc
            if cur_fd is not None:
                try:
                    cur_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except OSError as exc:
                    raise ValueError(f"Refusing symlink or non-directory path segment: {name!r}") from exc
                opened.append(cur_fd)
                if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                    raise ValueError(f"Expected directory at path segment: {name!r}")
                if _is_posix() and hasattr(os, "fchmod"):
                    os.fchmod(cur_fd, 0o700)
            else:
                if _is_link_or_junction(cur_path) or stat.S_ISLNK((st := cur_path.lstat()).st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise ValueError(f"Refusing symlink or non-directory path segment: {name!r}")
                if _is_posix():
                    os.chmod(cur_path, 0o700)
        return opened
    except Exception:
        _close_all(opened)
        raise


def cleanup_ephemeral_audit_home(path: Path) -> None:
    """Remove an ephemeral audit home directory tree including read-only copied auth files."""
    if not path.exists() or _is_link_or_junction(path):
        return
    root_resolved, retried = path.resolve(), set()
    def _chmod_if_inside(candidate: Path) -> None:
        if not _is_link_or_junction(candidate) and candidate.resolve().is_relative_to(root_resolved):
            os.chmod(candidate, 0o700)
    def _onexc(func: object, target: str, _exc: BaseException) -> None:
        target_path = Path(target)
        try:
            if target_path.resolve() != root_resolved:
                _chmod_if_inside(target_path.parent)
            _chmod_if_inside(target_path)
            if func in {os.unlink, os.remove, os.rmdir} and callable(func):
                func(target)
            elif target_path not in retried and not _is_link_or_junction(target_path) and target_path.is_dir() and target_path.resolve().is_relative_to(root_resolved):
                retried.add(target_path)
                shutil.rmtree(target_path, onexc=_onexc)
        except OSError:
            return
    shutil.rmtree(path, onexc=_onexc)


def _read_allowlisted_auth_bytes(source_root: Path, parts: tuple[str, ...], *, source_root_fd: int | None = None) -> bytes | None:
    rel = "/".join(parts)
    if source_root_fd is not None:
        src_opened, cur_fd = [], source_root_fd
        try:
            for part in parts[:-1]:
                try:
                    cur_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except FileNotFoundError:
                    return None
                except OSError as exc:
                    raise ValueError(f"Refusing unsafe or unreadable auth parent for {rel!r}") from exc
                src_opened.append(cur_fd)
            try:
                src_fd = os.open(parts[-1], _FILE_OPEN_FLAGS, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise ValueError(f"Refusing symlink or unreadable auth file {rel!r}") from exc
            return _read_bounded_auth_fd(src_fd, rel)
        finally:
            _close_all(src_opened)
    cur = source_root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError(f"Refusing unsafe or unreadable auth parent for {rel!r}") from exc
        if _is_link_or_junction(cur) or stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Refusing unsafe or unreadable auth parent for {rel!r}")
    src_file = cur / parts[-1]
    try:
        leaf_st = src_file.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Refusing symlink or unreadable auth file {rel!r}") from exc
    if _is_link_or_junction(src_file) or stat.S_ISLNK(leaf_st.st_mode) or not stat.S_ISREG(leaf_st.st_mode) or not src_file.resolve().is_relative_to(source_root):
        raise ValueError(f"Refusing symlink or non-regular auth file {rel!r}")
    try:
        return _read_bounded_auth_fd(os.open(src_file, _FILE_OPEN_FLAGS), rel)
    except OSError as exc:
        raise ValueError(f"Refusing unreadable auth file {rel!r}") from exc


def _write_allowlisted_auth_bytes(dest_home: Path, parts: tuple[str, ...], data: bytes, *, dest_home_fd: int | None = None) -> None:
    rel = "/".join(parts)
    dest_opened = _ensure_private_dirs(dest_home, parts[:-1], root_fd=dest_home_fd)
    try:
        dest_file = dest_home.joinpath(*parts)
        try:
            dest_fd = (
                os.open(parts[-1], _DEST_CREATE_FLAGS, 0o600, dir_fd=dest_opened[-1] if dest_opened else dest_home_fd)
                if dest_home_fd is not None
                else os.open(dest_file, _DEST_CREATE_FLAGS, 0o600)
            )
        except OSError as exc:
            raise ValueError(f"Refusing to overwrite or follow link at {rel!r}") from exc
        _write_readonly_auth_fd(dest_fd, data, None if dest_home_fd is not None else dest_file)
    finally:
        _close_all(dest_opened)


def _resolve_source_home_root(source_home: Path | None, validated_parts: tuple[tuple[str, ...], ...]) -> Path | None:
    if source_home is None or not validated_parts:
        return None
    source_path = Path(source_home)
    if _is_link_or_junction(source_path):
        raise ValueError(f"Source home must not be a symlink or junction: {source_home}")
    if not source_path.exists():
        return None
    if not source_path.is_dir():
        raise ValueError(f"Source home is not a readable directory: {source_home}")
    return source_path.resolve()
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
    if _is_link_or_junction(base_path) or (base_path.exists() and not base_path.is_dir()):
        raise ValueError(f"Ephemeral base directory must be a real directory: {base_dir}")
    base_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    base_root = base_path.resolve()
    home_dir, tmp_dir, created_home, created_tmp, open_fds, use_dir_fd = base_root / "home", base_root / "tmp", False, False, [], _supports_dir_fd()
    try:
        source_root = _resolve_source_home_root(source_home, validated_parts)
        base_fd = home_fd = source_fd = None
        if use_dir_fd:
            base_fd = os.open(base_root, _DIR_OPEN_FLAGS)
            open_fds.append(base_fd)
            _check_base_dir_stat(os.fstat(base_fd), base_dir)
        else:
            _check_base_dir_stat(base_root.lstat(), base_dir)
        home_opened = _ensure_private_dirs(base_root, ("home",), root_fd=base_fd, exist_ok=False)
        open_fds.extend(home_opened)
        home_fd = home_opened[0] if home_opened else None
        created_home = True
        _close_all(_ensure_private_dirs(base_root, ("tmp",), root_fd=base_fd, exist_ok=False))
        created_tmp = True
        for xdg_parts in ((".config",), (".cache",), (".local", "state")):
            _close_all(_ensure_private_dirs(home_dir, xdg_parts, root_fd=home_fd))
        if source_root is not None:
            if use_dir_fd:
                try:
                    source_fd = os.open(source_root, _DIR_OPEN_FLAGS)
                except OSError as exc:
                    raise ValueError(f"Source home is not a readable directory: {source_home}") from exc
                open_fds.append(source_fd)
            for parts in validated_parts:
                if (data := _read_allowlisted_auth_bytes(source_root, parts, source_root_fd=source_fd)) is not None:
                    _write_allowlisted_auth_bytes(home_dir, parts, data, dest_home_fd=home_fd)
    except Exception:
        _close_all(open_fds)
        open_fds.clear()
        for created, target in ((created_home, home_dir), (created_tmp, tmp_dir)):
            if created:
                cleanup_ephemeral_audit_home(target)
        raise
    finally:
        _close_all(open_fds)

    env = {"HOME": str(home_dir), "XDG_CONFIG_HOME": str(home_dir / ".config"), "XDG_CACHE_HOME": str(home_dir / ".cache"), "XDG_STATE_HOME": str(home_dir / ".local" / "state"), "TMPDIR": str(tmp_dir), "TEMP": str(tmp_dir), "TMP": str(tmp_dir)}
    if not _is_posix():
        env.update({"USERPROFILE": str(home_dir), "APPDATA": str(home_dir / ".config"), "LOCALAPPDATA": str(home_dir / ".local" / "state")})
        drive, tail = os.path.splitdrive(str(home_dir))
        if drive:
            env.update({"HOMEDRIVE": drive, "HOMEPATH": tail})
    return env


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
