#!/usr/bin/env python3
"""Sync evergreen Code Mower global builder rules across local and hosted AI tools (#1290)."""

from __future__ import annotations

import argparse
import difflib
import errno
import fnmatch
import hashlib
import json
import os
import secrets
import stat
import sys
from collections import namedtuple
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any

from . import config, file_locks

SYNC_RULES_SCHEMA, SYNC_STATE_SCHEMA, STATE_FILENAME, LOCK_FILENAME = "code_mower.agent_sync_rules.v1", "code_mower.agent_rules_state.v1", "agent-rules-state.json", ".agent-sync-rules.lock"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR, BEGIN_MARKER, END_MARKER = 0, 1, 2, "<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->", "<!-- END CODE_MOWER_GLOBAL_RULES -->"
MAX_RULE_BYTES, MAX_STATE_BYTES, LOCK_TIMEOUT_SECONDS, SYSTEM_SYSTEMD_DIR = 2 * 1024 * 1024, 128 * 1024, 10.0, Path("/etc/systemd/system")
DEFAULT_TOOLS: tuple[str, ...] = ("antigravity", "claude", "codex", "grok-build", "grok-bot", "muse")
TOOL_ALIASES, AUDIT_RUNNER_GUARDED_TOOLS, _FALSY_ENV = {"cursor": "grok-build"}, frozenset({"claude", "codex"}), frozenset({"", "0", "false"})
ToolSpec = namedtuple("ToolSpec", "tool_id display_name builder_token pr_label hosted frontmatter extra_note decision_prompt_hint", defaults=(False, None, None, None))
_MARKDOWN_DECISION_CARD_HINT = "use a compact numbered Markdown Decision Card ending with `\"Reply 'Go' for Option 1 (Recommended)\"`"
def decision_prompt_hint_for(spec: ToolSpec) -> str:
    """Return the harness-specific interactive choice widget or Markdown Decision Card hint."""
    return spec.decision_prompt_hint or _MARKDOWN_DECISION_CARD_HINT
TOOL_SPECS: Mapping[str, ToolSpec] = {
    "antigravity": ToolSpec("antigravity", "Antigravity", "antigravity", "builder:antigravity", frontmatter="---\ntrigger: always_on\n---\n", decision_prompt_hint=f"use an interactive `ask_question` choice card (Option 1 `(Recommended)` first), or {_MARKDOWN_DECISION_CARD_HINT}"),
    "claude": ToolSpec("claude", "Claude Code", "claude", "builder:claude", decision_prompt_hint=f"use an interactive `AskUserQuestion` choice card (Option 1 `(Recommended)` first), or {_MARKDOWN_DECISION_CARD_HINT}"),
    "codex": ToolSpec("codex", "Codex", "codex", "builder:codex", decision_prompt_hint=f"use an interactive `request_user_input` choice card when available (Option 1 `(Recommended)` first), or {_MARKDOWN_DECISION_CARD_HINT}"),
    "grok-build": ToolSpec("grok-build", "Grok Build (formerly Cursor)", "cursor", "builder:cursor", extra_note="In Policy Spec v2 repos (`.code-mower/policy.yml`), `CODE_MOWER_BUILDER:grok-build` / `builder:grok-build` may also be used directly."),
    "grok-bot": ToolSpec("grok-bot", "Grok Bot", "grok-bot", "builder:grok-bot", hosted=True, extra_note="If a `Co-Authored-By:` trailer is present, place `CODE_MOWER_BUILDER:grok-bot` directly above it with no blank line."),
    "muse": ToolSpec("muse", "Muse", "muse", "builder:muse", hosted=True),
    "devin": ToolSpec("devin", "Devin", "devin", "builder:devin", hosted=True),
}
SUPPORTED_TOOLS = frozenset((*TOOL_SPECS, *TOOL_ALIASES))

class AgentSyncError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message
def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentSyncError("UNSAFE_PATH" if exc.errno in {errno.ELOOP, errno.ENOTDIR} else "FS_ERROR", f"unable to inspect path: {path.name}") from exc
def _resolve_home(home: Path | None, env: Mapping[str, str]) -> Path:
    try:
        resolved = home if home is not None else (Path(raw) if (raw := str(env.get("HOME") or env.get("USERPROFILE") or "").strip()) else Path.home())
    except (RuntimeError, OSError) as exc:
        raise AgentSyncError("CONFIG_ERROR", "unable to resolve home directory") from exc
    if not resolved.is_absolute():
        raise AgentSyncError("CONFIG_ERROR", "home directory path must be absolute")
    return resolved
def _norm_sys_root(p: Path) -> Path:
    return Path("/private", *p.parts[1:]) if (sys.platform == "darwin" and len(p.parts) >= 2 and p.parts[0] == "/" and p.parts[1] in {"var", "tmp", "etc"}) else p
def _expand_env_dir(raw: str, home: Path) -> Path:
    d = home if raw == "~" else ((home / raw[2:]) if raw.startswith(("~/", "~\\")) else Path(raw))
    if not d.is_absolute():
        raise AgentSyncError("CONFIG_ERROR", "configured directory path must be absolute")
    return d
def _resolve_state_location(*, env: Mapping[str, str], home: Path) -> Path:
    if raw := str(env.get("CODE_MOWER_CONFIG_DIR") or "").strip():
        return _expand_env_dir(raw, home) / STATE_FILENAME
    return (_expand_env_dir(raw, home) / "code-mower" / STATE_FILENAME) if ((raw := str(env.get("XDG_CONFIG_HOME") or "").strip()) and (raw == "~" or raw.startswith(("~/", "~\\")) or Path(raw).is_absolute())) else (home / ".config/code-mower" / STATE_FILENAME)
def resolve_state_path(*, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    return _resolve_state_location(env=(eff := os.environ if env is None else env), home=_resolve_home(home, eff))
def _dir_nodes(d: Path) -> list[Path]:
    return [Path(d.anchor).joinpath(*rel[:i]) for i in range(1, len(rel) + 1)] if (rel := d.relative_to(Path(d.anchor)).parts if d.is_relative_to(Path(d.anchor)) else ()) else [d]
def _inspect_dir_chain(directory: Path, *, label: str) -> bool:
    if ".." in (d := _norm_sys_root(directory)).parts:
        raise AgentSyncError("UNSAFE_PATH", f"invalid directory for {label}")
    for node in _dir_nodes(d):
        if (st := _lstat_or_none(node)) is None:
            return False
        if (is_link := stat.S_ISLNK(st.st_mode) or os.path.isjunction(node)) or not stat.S_ISDIR(st.st_mode):
            raise AgentSyncError("UNSAFE_PATH" if is_link else "CONFIG_ERROR", f"invalid directory for {label}")
    return True
def _inspect_path_under(target: Path, *, max_bytes: int, label: str) -> os.stat_result | None:
    if not _inspect_dir_chain(target.parent, label=label) or (st := _lstat_or_none(target)) is None:
        return None
    if stat.S_ISLNK(st.st_mode) or os.path.isjunction(target) or not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        raise AgentSyncError("FILE_TOO_LARGE" if (not stat.S_ISLNK(st.st_mode) and not os.path.isjunction(target) and stat.S_ISREG(st.st_mode)) else "UNSAFE_PATH", f"invalid target file for {label}")
    return st
def _win_k32() -> tuple[Any, Any, int]:
    import ctypes
    if (windll := getattr(ctypes, "windll", None)) is None:
        return ctypes, None, -1
    k32 = windll.kernel32
    k32.CreateFileW.restype, k32.CreateFileW.argtypes, k32.CloseHandle.argtypes, k32.GetFileInformationByHandle.argtypes, k32.SetFileInformationByHandle.argtypes = ctypes.c_void_p, [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p], [ctypes.c_void_p], [ctypes.c_void_p, ctypes.c_void_p], [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    return ctypes, k32, ctypes.c_void_p(-1).value
@contextmanager
def _pinned_dir(directory: Path, *, create: bool, dir_mode: int, label: str) -> Iterator[int | None]:
    if ".." in (d := _norm_sys_root(directory)).parts:
        raise AgentSyncError("UNSAFE_PATH", f"invalid directory for {label}")
    if sys.platform == "win32" or not hasattr(os, "O_DIRECTORY") or os.open not in os.supports_dir_fd or os.rename not in os.supports_dir_fd:
        handles, (ctypes_mod, k32, invalid_h) = [], (_win_k32() if sys.platform == "win32" else (None, None, -1))
        try:
            for node in _dir_nodes(d):
                if (st := _lstat_or_none(node)) is None:
                    if not create:
                        raise AgentSyncError("FS_ERROR", f"invalid directory for {label}")
                    try:
                        with suppress(FileExistsError):
                            node.mkdir(mode=dir_mode)
                    except OSError as exc:
                        raise AgentSyncError("FS_ERROR", f"invalid directory for {label}") from exc
                    st = _lstat_or_none(node)
                if k32 is not None:
                    if (h := k32.CreateFileW(str(node), 0x81, 0x03, None, 3, 0x02200000, None)) in (None, 0, invalid_h) or (handles.append(h) or not k32.GetFileInformationByHandle(h, ctypes_mod.byref(info := (ctypes_mod.c_uint32 * 13)()))):
                        raise AgentSyncError("FS_ERROR", f"invalid directory for {label}")
                    if (info[0] & 0x400) or not (info[0] & 0x10):
                        raise AgentSyncError("UNSAFE_PATH" if (info[0] & 0x400) else "CONFIG_ERROR", f"invalid directory for {label}")
                elif st is None or (is_link := stat.S_ISLNK(st.st_mode) or os.path.isjunction(node)) or not stat.S_ISDIR(st.st_mode):
                    raise AgentSyncError("UNSAFE_PATH" if (st is not None and is_link) else "CONFIG_ERROR", f"invalid directory for {label}")
            yield None
        finally:
            [k32.CloseHandle(h) for h in reversed(handles)] if k32 is not None else None
        return
    walk_flag, nofollow, cur_fd = (getattr(os, "O_SEARCH", getattr(os, "O_EXEC", 0x40000000)) if sys.platform == "darwin" else getattr(os, "O_PATH", getattr(os, "O_SEARCH", getattr(os, "O_EXEC", os.O_RDONLY)))), getattr(os, "O_NOFOLLOW", 0), None
    flags, base = (walk_flag | os.O_DIRECTORY | nofollow), (d if sys.platform == "darwin" else Path(d.anchor))
    try:
        if sys.platform == "darwin":
            while create and base != base.parent and _lstat_or_none(base) is None:
                base = base.parent
            nfa = getattr(os, "O_NOFOLLOW_ANY", 0x20000000)
            try:
                cur_fd = os.open(str(base), walk_flag | os.O_DIRECTORY | nfa)
            except OSError as exc:
                if exc.errno not in {errno.EINVAL, getattr(errno, "ENOTSUP", -1)} or walk_flag == os.O_RDONLY:
                    raise
                flags, cur_fd = (os.O_RDONLY | os.O_DIRECTORY | nofollow), os.open(str(base), os.O_RDONLY | os.O_DIRECTORY | nfa)
        else:
            cur_fd = os.open(str(base), flags)
        for part in (d.relative_to(base).parts if d.is_relative_to(base) else ()):
            try:
                nxt = os.open(part, flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, dir_mode, dir_fd=cur_fd)
                nxt = os.open(part, flags, dir_fd=cur_fd)
            cur_fd, _ = nxt, os.close(cur_fd)
    except OSError as exc:
        os.close(cur_fd) if cur_fd is not None else None
        raise AgentSyncError("UNSAFE_PATH" if exc.errno in {errno.ELOOP, errno.ENOTDIR} else "FS_ERROR", f"invalid directory for {label}") from exc
    try:
        yield cur_fd
    finally:
        os.close(cur_fd)
def _read_pinned(target: Path, *, max_bytes: int, label: str) -> tuple[os.stat_result | None, bytes | None]:
    if _inspect_path_under(target, max_bytes=max_bytes, label=label) is None:
        return None, None
    try:
        with _pinned_dir(target.parent, create=False, dir_mode=0o755, label=label) as dir_fd, os.fdopen(os.open(target.name if dir_fd is not None else str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), **({"dir_fd": dir_fd} if dir_fd is not None else {})), "rb") as fh:
            if not stat.S_ISREG((st := os.fstat(fh.fileno())).st_mode) or st.st_size > max_bytes or len(data := fh.read(max_bytes + 1)) > max_bytes:
                raise AgentSyncError("FILE_TOO_LARGE" if stat.S_ISREG(st.st_mode) else "UNSAFE_PATH", f"invalid target file for {label}")
            return st, data
    except OSError as exc:
        raise AgentSyncError("UNSAFE_PATH" if exc.errno == errno.ELOOP else "FS_ERROR", f"unable to read {label}") from exc
@contextmanager
def _sync_lock(lock_path: Path, *, readonly: bool = False) -> Iterator[None]:
    _inspect_path_under(lock_path, max_bytes=4096, label=LOCK_FILENAME)
    if readonly and (sys.platform == "win32" or file_locks.fcntl is None):
        return (yield)
    with ExitStack() as stack:
        try:
            dir_fd = stack.enter_context(_pinned_dir(lock_path.parent, create=not readonly, dir_mode=0o700, label=LOCK_FILENAME))
            ref, dfd = (lock_path.name, {"dir_fd": dir_fd}) if dir_fd is not None else (str(lock_path), {})
            fh = stack.enter_context(os.fdopen(os.open(ref, ((os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)) if readonly else (os.O_CREAT | os.O_RDWR)) | getattr(os, "O_NOFOLLOW", 0), 0o600, **dfd), "r" if readonly else "r+", encoding="utf-8"))
            if readonly:
                deadline = file_locks.time.monotonic() + LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        file_locks.fcntl.flock(fh.fileno(), file_locks.fcntl.LOCK_SH | file_locks.fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if file_locks.time.monotonic() >= deadline:
                            raise file_locks.FileLockError("timed out waiting for shared lock") from None
                        file_locks.time.sleep(0.05)
            else:
                stack.enter_context(file_locks.exclusive_handle_lock(fh, timeout_seconds=LOCK_TIMEOUT_SECONDS))
        except (file_locks.FileLockError, OSError) as exc:
            if readonly and isinstance(exc, (FileNotFoundError, PermissionError)):
                return (yield)
            raise AgentSyncError("LOCK_TIMEOUT" if isinstance(exc, file_locks.FileLockError) else "FS_ERROR", f"unable to lock {LOCK_FILENAME}") from exc
        yield
def _fp(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
def _safe_unlink(ref: str, dfd: dict[str, int]) -> None:
    with suppress(OSError):
        os.unlink(ref, **dfd)
def _write_fd(fd: int, data: bytes, mode: int, chmod_path: str | None = None) -> None:
    with os.fdopen(fd, "wb") as fh:
        (os.fchmod(fh.fileno(), mode) if hasattr(os, "fchmod") else (os.chmod(chmod_path, mode) if chmod_path else None)), fh.write(data), fh.flush(), os.fsync(fh.fileno())
def _rename_noreplace(tmp_ref: str, tgt_ref: str, dir_fd: int | None) -> None:
    if sys.platform == "win32":
        return os.rename(tmp_ref, tgt_ref)
    import ctypes
    lib, sym, flag = (("libSystem.B.dylib", "renameatx_np", 4) if sys.platform == "darwin" else ((None, "renameat2", 1) if sys.platform.startswith("linux") else (None, "", 0)))
    if not sym or dir_fd is None or not hasattr(cdll := ctypes.CDLL(lib, use_errno=True), sym):
        raise OSError(errno.ENOTSUP, "atomic no-clobber rename unavailable")
    (fn := getattr(cdll, sym)).argtypes, fn.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint], ctypes.c_int
    if fn(dir_fd, os.fsencode(tmp_ref), dir_fd, os.fsencode(tgt_ref), flag) != 0:
        raise (FileExistsError if (err := ctypes.get_errno()) == errno.EEXIST else OSError)(err, os.strerror(err), tgt_ref)
def _win_replace_posix(ctypes_mod: Any, k32: Any, invalid_h: int, tmp_ref: str, tgt_ref: str) -> None:
    name_bytes = tgt_ref.encode("utf-16-le")
    class _RI(ctypes_mod.Structure):
        _fields_ = [("Flags", ctypes_mod.c_uint32), ("RootDirectory", ctypes_mod.c_void_p), ("FileNameLength", ctypes_mod.c_uint32), ("FileName", ctypes_mod.c_ubyte * (len(name_bytes) + 2))]
    if (ht := k32.CreateFileW(tmp_ref, 0x10000, 0x07, None, 3, 0, None)) in (None, 0, invalid_h):
        raise OSError(errno.EACCES, "unable to open temp file for rename", tmp_ref)
    try:
        if not k32.SetFileInformationByHandle(ht, 22, ctypes_mod.byref(ri := _RI(0x03, None, len(name_bytes), (ctypes_mod.c_ubyte * (len(name_bytes) + 2)).from_buffer_copy(name_bytes + b"\x00\x00"))), ctypes_mod.sizeof(ri)):
            raise OSError(errno.EACCES, "atomic replace failed", tgt_ref)
    finally:
        k32.CloseHandle(ht)
def _atomic_write_text(target: Path, content: str, *, default_mode: int, dir_mode: int = 0o755, label: str, max_bytes: int, expected_fp: tuple[int, int, int, int] | None = None, expected_bytes: bytes | None = None, check_concurrent: bool = False, before_replace: Callable[[], None] | None = None) -> None:
    if len(encoded := content.encode("utf-8")) > max_bytes:
        raise AgentSyncError("FILE_TOO_LARGE", f"rendered content exceeds size limit for {label}")
    if (existing := _inspect_path_under(target, max_bytes=max_bytes, label=label)) is not None and check_concurrent and expected_fp is None:
        raise AgentSyncError("CONCURRENT_MODIFICATION", f"target created concurrently during sync for {label}; rerun safely")
    mode, nofollow, in_cb = (stat.S_IMODE(existing.st_mode) if existing is not None else default_mode), getattr(os, "O_NOFOLLOW", 0), False
    with _pinned_dir(target.parent, create=True, dir_mode=dir_mode, label=label) as dir_fd:
        dir_id = (dst.st_dev, dst.st_ino) if (dir_fd is None and (dst := _lstat_or_none(target.parent)) is not None) else None
        dfd, sdfd, tmp_name = ({"dir_fd": dir_fd} if dir_fd is not None else {}), ({"src_dir_fd": dir_fd, "dst_dir_fd": dir_fd} if dir_fd is not None else {}), f".{target.name}.{secrets.token_hex(6)}.tmp"
        tgt_ref, cand_tmp, tmp_ref = (target.name, tmp_name, None) if dir_fd is not None else (str(target), str(target.parent / tmp_name), None)
        def _pin_check() -> None:
            if dir_fd is None and (not _inspect_dir_chain(target.parent, label=label) or (cs := _lstat_or_none(target.parent)) is None or (cs.st_dev, cs.st_ino) != dir_id):
                raise AgentSyncError("UNSAFE_PATH", f"invalid directory for {label}")
        try:
            _pin_check(), (fd := os.open(cand_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, mode, **dfd))
            tmp_ref = cand_tmp
            _write_fd(fd, encoded, mode, None if dir_fd is not None else cand_tmp)
            if check_concurrent and expected_fp is not None:
                (ctypes_mod, k32, invalid_h), msvcrt_mod = (_win_k32() if sys.platform == "win32" else (None, None, -1)), None
                if sys.platform == "win32":
                    with suppress(ImportError):
                        import msvcrt as msvcrt_mod  # type: ignore[import-not-found]
                if sys.platform == "win32" and k32 is not None and msvcrt_mod is not None:
                    if (ht := k32.CreateFileW(tgt_ref, 0x80000000, 0x05, None, 3, 0x00200000, None)) in (None, 0, invalid_h):
                        raise (FileNotFoundError if k32.GetLastError() == 2 else file_locks.FileLockError)("unable to lock target")
                    lock_ctx, lk_mgr = os.fdopen(msvcrt_mod.open_osfhandle(ht, os.O_RDONLY), "rb"), nullcontext()
                else:
                    lock_ctx, lk_mgr = (lf := os.fdopen(os.open(tgt_ref, os.O_RDWR | nofollow | getattr(os, "O_NONBLOCK", 0), **dfd), "r+b")), file_locks.exclusive_handle_lock(lf, timeout_seconds=LOCK_TIMEOUT_SECONDS)
                with lock_ctx as lock_fh, lk_mgr:
                    cur_st, fd_st = os.lstat(tgt_ref, **dfd), os.fstat(lock_fh.fileno())
                    if stat.S_ISLNK(cur_st.st_mode) or not stat.S_ISREG(cur_st.st_mode):
                        raise AgentSyncError("UNSAFE_PATH", f"invalid target file for {label}")
                    if _fp(cur_st) != expected_fp or (fd_st.st_dev, fd_st.st_ino) != (cur_st.st_dev, cur_st.st_ino) or (expected_bytes is not None and lock_fh.read() != expected_bytes) or _fp(st_post := os.lstat(tgt_ref, **dfd)) != expected_fp or (st_post.st_dev, st_post.st_ino) != (fd_st.st_dev, fd_st.st_ino):
                        raise AgentSyncError("CONCURRENT_MODIFICATION", f"target modified concurrently during sync for {label}; rerun safely")
                    _win_replace_posix(ctypes_mod, k32, invalid_h, tmp_ref, tgt_ref) if (sys.platform == "win32" and k32 is not None) else os.replace(tmp_ref, tgt_ref, **sdfd)
            elif check_concurrent:
                _pin_check()
                try:
                    os.link(tmp_ref, tgt_ref, **sdfd), _safe_unlink(tmp_ref, dfd)
                except FileExistsError:
                    raise
                except OSError:
                    _rename_noreplace(tmp_ref, tgt_ref, dir_fd)
            else:
                if before_replace is not None:
                    in_cb = True
                    before_replace()
                    in_cb = False
                _pin_check(), os.replace(tmp_ref, tgt_ref, **sdfd)
            tmp_ref = None
        except BaseException as exc:
            _safe_unlink(tmp_ref, dfd) if tmp_ref is not None else None
            if in_cb or isinstance(exc, AgentSyncError) or not isinstance(exc, (file_locks.FileLockError, OSError)):
                raise
            code = "UNSAFE_PATH" if (isinstance(exc, OSError) and exc.errno == errno.ELOOP) else ("CONCURRENT_MODIFICATION" if (check_concurrent and ((isinstance(exc, FileExistsError) and expected_fp is None) or (isinstance(exc, FileNotFoundError) and expected_fp is not None))) else ("LOCK_TIMEOUT" if isinstance(exc, file_locks.FileLockError) else "FS_ERROR"))
            raise AgentSyncError(code, f"failed to write {label}") from exc
def _service_is_audit_runner(entry: os.DirEntry[str], suffix: str) -> bool:
    if fnmatch.fnmatchcase(name := entry.name.lower(), "actions.runner.*audit*"):
        return True
    with suppress(OSError):
        return name.startswith("actions.runner.") and name.endswith(suffix) and stat.S_ISREG((st := os.stat(entry.path)).st_mode) and st.st_size <= 65536 and b"code-mower-audit" in Path(entry.path).read_bytes().lower()
    return False
def detect_audit_runner_host(*, home: Path, env: Mapping[str, str]) -> list[str]:
    reasons = [r for cond, r in ((str(env.get("CODE_MOWER_LOCAL_AUDIT_LANE") or "").strip().lower() not in _FALSY_ENV, "env:CODE_MOWER_LOCAL_AUDIT_LANE"), (_lstat_or_none(home / "code-mower-audit-runners") is not None, "dir:code-mower-audit-runners")) if cond]
    for svc_dir, suffix, tag in ((home / "Library/LaunchAgents", ".plist", "launch_agent:actions.runner.*audit*"), (home / ".config/systemd/user", ".service", "systemd_unit:actions.runner.*audit*"), (SYSTEM_SYSTEMD_DIR, ".service", "systemd_unit:actions.runner.*audit*")):
        if tag not in reasons and (st := _lstat_or_none(svc_dir)) is not None and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and not os.path.isjunction(svc_dir):
            with suppress(OSError):
                if any(_service_is_audit_runner(e, suffix) for e in os.scandir(svc_dir)):
                    reasons.append(tag)
    return reasons
_DEFAULT_PROTECTED_PATHS_MD = ", ".join(f"`{path}`" for path in config.DEFAULT_PROTECTED_PATHS)
def render_evergreen_rules(spec: ToolSpec, *, hosted_heading: str | None = None) -> str:
    title, extra = (hosted_heading or f"Code Mower Global Builder Rules ({spec.display_name})"), (f" {spec.extra_note}" if spec.extra_note else "")
    return (
        f"# {title}\n\n"
        "Applies in any repo configured with Code Mower (`.code-mower/policy.yml` or `.code-mower/AGENT_RULES.md`).\n\n"
        "1. **Repo truth first:** Read `.code-mower/policy.yml` and `.code-mower/AGENT_RULES.md` (when present on the target base branch) for active `blocker_severities`, `p2_round_limit`, `protected_paths`, and lane profiles (if repo files cannot be read, pause for the repo owner before merging or editing protected/policy files); use the installed `code-mower` CLI and never hardcode stale template versions.\n"
        f"2. **Builder provenance (strict):** End every commit with a blank line followed by `CODE_MOWER_BUILDER:{spec.builder_token}`, preserving it across amends, rebases, and squashes.{extra} Apply `{spec.pr_label}` on PRs and never self-audit your own PR or strip/mislabel provenance to evade independent cross-vendor review.\n"
        f"3. **PR sizing & local preflight:** Keep PRs `<= 600` changed lines and `<= 15` files; commit first, run focused tests/linters, then run `code-mower preflight --builder {spec.builder_token}` before every push (pass `--base <target-ref>` when targeting a non-default base branch; advisory only, never replaces peer audits or `code-mower/gate`). On multi-agent workstations, do not run `code-mower agent setup` (leave `agent.json` unset) and pass `--builder {spec.builder_token}` explicitly instead.\n"
        f"4. **Merge authorization clarity:** Squash-merge only when explicitly asked by the repo owner or covered by a standing repo/user merge-authority contract — and only when required CI checks and `code-mower/gate` report `SUCCESS` on the exact current head SHA. Do not pre-queue `gh pr merge --auto` as a builder (`code-mower:auto-merge` is an owner opt-in for gate-managed auto-merge only); wait for required CI and `code-mower/gate` `SUCCESS` on the exact head SHA, then run `gh pr merge <N> --squash --delete-branch --match-head-commit <head-sha>` passing a `--body-file` carrying the active `CODE_MOWER_BUILDER:<token>` trailer per Rule 2 (default `CODE_MOWER_BUILDER:{spec.builder_token}`). Never use `gh pr merge --admin` or bypass branch protection.\n"
        f"5. **Owner-only merges on protected paths:** Any PR touching protected paths (repo-configured `protected_paths` in `.code-mower/policy.yml` — merged with baseline defaults {_DEFAULT_PROTECTED_PATHS_MD}, plus gate code) must be approved and merged by the repo owner (never silently self-merged by a builder; see Rule 9 for explicit owner-directed execution), matching the Hosted Cloud Gate's protected-path hold.\n"
        "6. **Never hand-edit verdict or override labels:** Never manually add or remove `*-audit-done`, `*-audit-blocked`, or `gate:override` labels; always route Code Mower workflow upgrades through `code-mower upgrade` (never hand-edit managed workflows or open per-agent workflow upgrade PRs).\n"
        f"7. **Blocked fix rounds & Round-6 protected-path check-in:** On blocked rounds, read the structured `Findings` list from the attested audit comment and fix all blocking findings (per the repo's `blocker_severities`, typically `P0`–`P2`) together in one clean commit with regression tests before re-pushing (re-running `code-mower preflight --builder {spec.builder_token}` first). On non-protected paths when repo policy enables `p2_round_limit` auto-graduation without requiring owner approval, genuine P2-only progress rounds (with `P0=0, P1=0`, green current-head CI, and at least one independent passing peer) auto-graduate at the repo's `p2_round_limit` (default `2` for `solo`, `4` for `team`, `6` for `regulated`) or earlier on single-lane P2 convergence (`2` rounds on `solo`, `3` on `team`); on protected paths (repo-configured `protected_paths` in `.code-mower/policy.yml` — merged with baseline defaults {_DEFAULT_PROTECTED_PATHS_MD}, plus gate code) or when owner approval is required, auto-graduation is disabled — pause at the repo's `p2_round_limit` or single-lane convergence threshold (or Round 6 when unset/disabled) if P2-only churn persists (with CI green and `P0=0, P1=0`) and ask the repo owner; only the owner authorizes `CODE_MOWER_DECISION` or `gate:override` (see Rule 9 for explicit owner-directed execution).\n"
        f"8. **Shared-workstation & worktree hygiene:** Do your own edits in an isolated worktree on a `{spec.builder_token}/<topic>` branch created from a freshly fetched `origin/<default-branch>` (or target base branch for stacked PRs; never a potentially stale local `main`). Never reset, rebase, check out, prune, remove, or push to another builder's branch or worktree (including temporary audit/preflight worktrees; read-only inspection is fine). On a primary `main` checkout, fast-forward (`git pull --ff-only`) only when it is already on `main` with a clean working tree—if it is on another branch or has uncommitted edits, leave it untouched and note why. Background watchers and scheduled jobs must never mutate a shared checkout (no `checkout`, `reset`, `pull`, or in-place build).\n"
        f"9. **Owner-directed decisions & merges:** Never silently self-waive findings or self-approve a protected-path hold on your own initiative. Whenever presenting 2+ options, pausing for a protected-path approval or P2 waiver check-in (present the PR number, exact head SHA, and blocking finding IDs or protected-path hold reason), or asking for any non-trivial decision, trade-off, or release confirmation, always lead with Option 1 `(Recommended)` first and 1–3 concise sentences of rationale (risk, velocity, reversibility, or cost), and {decision_prompt_hint_for(spec)}. Once the repo owner explicitly confirms in the active conversation (e.g., `\"Go\"`, `\"waive and merge\"`, `\"approve it\"`, `\"merge it for me\"`, or `\"just do it\"`), execute the approved action directly (never making the owner copy-paste commands you can run) — for PR holds, run `code-mower decide --repo <owner/repo> --pr <N> --head-sha <sha> --waive <lane>:<id> ... --note \"Owner-directed: <brief rationale>\" --post` and/or `--approve-protected-path --post` (as separate commands if both holds apply, adding `--wait` on the final command) directly using the authenticated `gh` session, then squash-merge per Rule 4 once CI is green and `code-mower/gate` reports `SUCCESS` (never `--admin`).\n"
        "10. **Zero-config multi-model council:** When the owner asks for a multi-model design, architecture, or roadmap review or council (e.g., \"run a council\", \"get Claude and Codex to review this design\"), run `code-mower council` directly when supported by the installed CLI (otherwise invoke the locally installed peer reviewer CLIs directly without asking for API keys or extra setup).\n"
    )
def render_hosted_bootstrap_pointer(spec: ToolSpec) -> str:
    trailer_hint = "after a blank line, or directly above any `Co-Authored-By:` trailer with no blank line" if spec.tool_id == "grok-bot" else "after a blank line"
    return "\n".join((
        "In any Code Mower repo (`.code-mower/policy.yml` or `.code-mower/AGENT_RULES.md`):",
        "1. Read `.code-mower/policy.yml` and `.code-mower/AGENT_RULES.md` (when present on the target base branch; if repo files cannot be read, pause for the repo owner before merging or editing protected/policy files per step 3) and follow active repo policy (defaulting to `<= 600` LOC / `<= 15` files and stopping at the repo's `p2_round_limit` (default `2`/`4`/`6` by preset, or Round 6 when unset) or single-lane convergence threshold for an owner check-in on protected paths per step 3 or owner-required P2 caps instead of pushing further P2-only rounds); commit first, run tests + "
        f"`code-mower preflight --builder {spec.builder_token}` (pass `--base <target-ref>` for non-default bases; advisory only, never replaces independent peer audits or `code-mower/gate`) before every push, and fix all blocking findings together with tests; work in an isolated worktree from fresh origin/<default-branch> (or target base branch), never mutate another builder's branch/worktree or a dirty shared checkout.",
        f"2. End every commit with `CODE_MOWER_BUILDER:{spec.builder_token}` ({trailer_hint}), preserve it across amends/rebases/squashes, and apply `{spec.pr_label}` on PRs.",
        f"3. Never self-audit, strip provenance, hand-edit verdict/override labels or managed workflows (use `code-mower upgrade`), self-apply owner `CODE_MOWER_DECISION`/`gate:override` without explicit owner direction after pausing (when pausing or asking for any decision/trade-off/release confirmation, lead with Option 1 `(Recommended)` + 1–3 sentence rationale and {decision_prompt_hint_for(spec)}; when explicitly directed by the owner in the active conversation, execute `code-mower decide ... --post` with `--wait` on the final command directly), bypass branch protection or owner-only merges on protected paths (repo-configured `protected_paths` in `.code-mower/policy.yml` — merged with baseline defaults {_DEFAULT_PROTECTED_PATHS_MD}, plus gate code), pre-queue `gh pr merge --auto`, or merge other than squash-only with owner approval (or standing contract), green CI + `code-mower/gate` `SUCCESS` on the exact `<head-sha>` passed to `--match-head-commit <head-sha>`, and a `--body-file` carrying the builder trailer per step 2.",
        "4. Repo policy updates flow through git (`.code-mower/policy.yml` + `.code-mower/AGENT_RULES.md`) whenever repo files are readable; this 5-line prompt avoids routine manual re-pasting.",
    )) + "\n"
def render_hosted_snippet(spec: ToolSpec) -> str:
    return (
        f"## Recommended: Immutable 5-Line Bootstrap Pointer ({spec.display_name})\n"
        "Paste once into the hosted web UI — all future policy updates flow automatically via git:\n\n"
        f"{render_hosted_bootstrap_pointer(spec).rstrip()}\n\n"
        f"## Full Reference Rules (optional fallback if {spec.display_name} cannot read repo files first)\n\n"
        f"{render_evergreen_rules(spec).rstrip()}\n"
    )
def _ensure_frontmatter(text: str, frontmatter: str, nl: str, *, label: str) -> str:
    if not (lines := text.splitlines(keepends=True)) or lines[0].rstrip("\r\n") != "---":
        return frontmatter.replace("\r\n", "\n").replace("\n", nl) + nl + text
    if (end_idx := next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") in {"---", "..."}), None)) is None:
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"unterminated YAML frontmatter in {label}")
    import yaml
    try:
        parsed = yaml.safe_load(fm_src := "".join(lines[1:end_idx]))
    except yaml.YAMLError as exc:
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"invalid YAML frontmatter in {label}") from exc
    if parsed is not None and not isinstance(parsed, dict):
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"YAML frontmatter must be a mapping in {label}")
    if (mapping := {} if parsed is None else parsed).get("trigger") == "always_on":
        return text
    cand, tokens = None, list(yaml.scan(fm_src))
    if not any(ln.lstrip().startswith("{") for ln in lines[1:end_idx]):
        if "trigger" not in mapping:
            cand = f"trigger: always_on{nl}{fm_src}"
        elif len(t_idx := [i for i in range(1, end_idx) if lines[i].startswith("trigger:")]) == 1:
            t_end = next((j for j in range(t_idx[0] + 1, end_idx) if lines[j].strip() and not lines[j].startswith((" ", "\t"))), end_idx)
            cand = "".join([*lines[1 : t_idx[0]], f"trigger: always_on{nl}", *lines[t_end:end_idx]]) if not any(isinstance(t, yaml.AnchorToken) and t_idx[0] <= t.start_mark.line + 1 < t_end for t in tokens) else None
    if cand is not None:
        with suppress(yaml.YAMLError):
            if yaml.safe_load(cand) == {**mapping, "trigger": "always_on"}:
                return f"{lines[0]}{cand}" + "".join(lines[end_idx:])
    if any(isinstance(t, (yaml.AnchorToken, yaml.AliasToken)) for t in tokens):
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"cannot safely rewrite aliased YAML trigger in {label}")
    return f"---{nl}{yaml.safe_dump({**mapping, 'trigger': 'always_on'}, sort_keys=False).replace('\r\n', '\n').replace('\n', nl)}---{nl}" + "".join(lines[end_idx + 1 :])
def merge_delimited_block(existing_text: str | None, body: str, *, label: str, frontmatter: str | None = None) -> str:
    nl, block = ("\r\n" if (existing_text and "\r\n" in existing_text) else "\n"), f"{BEGIN_MARKER}{'\r\n' if (existing_text and '\r\n' in existing_text) else '\n'}{body.strip().replace('\r\n', '\n').replace('\n', '\r\n' if (existing_text and '\r\n' in existing_text) else '\n')}{'\r\n' if (existing_text and '\r\n' in existing_text) else '\n'}{END_MARKER}"
    if not existing_text:
        return f"{(frontmatter.replace('\r\n', '\n').replace('\n', nl) + nl) if frontmatter else ''}{block}{nl}"
    lines = (base := _ensure_frontmatter(existing_text, frontmatter, nl, label=label) if frontmatter else existing_text).splitlines(keepends=True)
    body_start = next((i + 1 for i in range(1, len(lines)) if lines[i].rstrip("\r\n") in {"---", "..."}), 0) if frontmatter else 0
    head, body_lines = "".join(lines[:body_start]), lines[body_start:]
    if any((BEGIN_MARKER in ln and ln.strip() != BEGIN_MARKER) or (END_MARKER in ln and ln.strip() != END_MARKER) for ln in body_lines):
        raise AgentSyncError("MALFORMED_MARKERS", f"marker must appear on its own line in {label}")
    begins, ends = [i for i, ln in enumerate(body_lines) if ln.strip() == BEGIN_MARKER], [i for i, ln in enumerate(body_lines) if ln.strip() == END_MARKER]
    if not begins and not ends:
        return f"{base}{'' if base.endswith(f'{nl}{nl}') else (nl if base.endswith(nl) else f'{nl}{nl}')}{block}{nl}"
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise AgentSyncError("MALFORMED_MARKERS", f"unbalanced or duplicated Code Mower markers in {label}")
    return head + "".join(body_lines[: begins[0]]) + f"{block}{nl}" + "".join(body_lines[ends[0] + 1 :])
def parse_tools_arg(raw_tools: Sequence[str] | str | None) -> tuple[list[str], set[str], set[str]]:
    if raw_tools is None:
        return list(DEFAULT_TOOLS), set(), set()
    if not (tokens := [p.strip().lower() for item in ([raw_tools] if isinstance(raw_tools, str) else list(raw_tools)) for p in item.split(",") if p.strip()]):
        raise AgentSyncError("INVALID_TOOLS", "at least one tool name is required for --tools")
    if bad := next((t for t in tokens if t not in SUPPORTED_TOOLS), None):
        raise AgentSyncError("UNKNOWN_TOOL", f"unsupported tool {bad!r}; expected one of: {', '.join(sorted(SUPPORTED_TOOLS))}")
    ordered = list(dict.fromkeys(TOOL_ALIASES.get(t, t) for t in tokens))
    return ordered, set(ordered), set(tokens)
def _read_hosted_state(state_path: Path, *, lock: bool = False) -> dict[str, str]:
    with (_sync_lock(state_path.parent / LOCK_FILENAME, readonly=True) if lock else nullcontext()):
        if (raw := _read_pinned(state_path, max_bytes=MAX_STATE_BYTES, label=STATE_FILENAME)[1]) is None:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise AgentSyncError("INVALID_STATE", "agent-rules-state.json is unreadable or invalid JSON") from exc
        if not isinstance(data, dict) or data.get("schema") != SYNC_STATE_SCHEMA or not isinstance(data.get("hosted_hashes"), dict):
            raise AgentSyncError("INVALID_STATE", f"agent-rules-state.json must have schema {SYNC_STATE_SCHEMA!r}")
        return {k: v for k, v in data["hosted_hashes"].items() if isinstance(k, str) and isinstance(v, str)}
def _write_state_json(state_path: Path, hashes: Mapping[str, str], *, before_replace: Callable[[], None] | None = None) -> None:
    _atomic_write_text(state_path, json.dumps({"schema": SYNC_STATE_SCHEMA, "hosted_hashes": dict(sorted(hashes.items()))}, indent=2, sort_keys=True) + "\n", default_mode=0o600, dir_mode=0o700, label=STATE_FILENAME, max_bytes=MAX_STATE_BYTES, before_replace=before_replace)
def _persist_hosted_updates(state_path: Path, updates: Mapping[str, str], *, before_commit: Callable[[], None] | None = None, _locked: bool = False) -> tuple[bool, dict[str, str]]:
    if not updates:
        return False, {}
    with (nullcontext() if _locked else _sync_lock(state_path.parent / LOCK_FILENAME)):
        prev = _read_hosted_state(state_path) if (existed := _inspect_path_under(state_path, max_bytes=MAX_STATE_BYTES, label=STATE_FILENAME) is not None) else {}
        return (_write_state_json(state_path, {**prev, **updates}, before_replace=before_commit), existed, prev)[1:]
def _rollback_hosted_state(state_path: Path, existed: bool, prev: Mapping[str, str], written: Mapping[str, str], *, _locked: bool = False) -> None:
    with (nullcontext() if _locked else _sync_lock(state_path.parent / LOCK_FILENAME)):
        cur = _read_hosted_state(state_path)
        restored = {k: v for k, v in {**cur, **{k: prev.get(k) for k in written if cur.get(k) == written[k]}}.items() if v is not None}
        if not existed and not restored:
            with _pinned_dir(state_path.parent, create=False, dir_mode=0o700, label=STATE_FILENAME) as dir_fd:
                _safe_unlink(state_path.name if dir_fd is not None else str(state_path), {"dir_fd": dir_fd} if dir_fd is not None else {})
        else:
            _write_state_json(state_path, restored)
def _plan_local_target(*, spec: ToolSpec, scope: str, target: Path, dry_run: bool, check: bool) -> tuple[dict[str, Any], tuple[Path, str, str, tuple[int, int, int, int] | None, bytes | None] | None]:
    existing_st, existing_bytes = _read_pinned(target, max_bytes=MAX_RULE_BYTES, label=(label := f"{spec.tool_id}:{target.name}"))
    try:
        existing_text = existing_bytes.decode("utf-8") if existing_bytes is not None else None
    except UnicodeDecodeError as exc:
        raise AgentSyncError("FS_ERROR", f"unable to read {label} as UTF-8") from exc
    if len((desired := merge_delimited_block(existing_text, render_evergreen_rules(spec), label=label, frontmatter=spec.frontmatter)).encode("utf-8")) > MAX_RULE_BYTES:
        raise AgentSyncError("FILE_TOO_LARGE", f"rendered content exceeds size limit for {label}")
    diff = (list(difflib.unified_diff((existing_text or "").splitlines(), desired.splitlines(), fromfile=str(target), tofile=str(target), lineterm="")) or [f"--- {target}", f"+++ {target}", "@@ -1 +1 @@", "# Line-ending or trailing-newline difference only"]) if ((changed := existing_text != desired) and dry_run) else []
    status = "up_to_date" if not changed else (("drifted" if check else ("would_create" if existing_text is None else "would_update")) if (check or dry_run) else ("created" if existing_text is None else "updated"))
    return {"tool": spec.tool_id, "display_name": spec.display_name, "kind": "local", "scope": scope, "path": str(target), "status": status, "changed": changed, "drifted": changed if check else False, **({"diff": "\n".join(diff) + "\n"} if diff else {})}, ((target, desired, label, _fp(existing_st) if existing_st is not None else None, existing_bytes) if (changed and not check and not dry_run) else None)
def _process_hosted(*, tool_id: str, state_key: str, display_name: str, snippet: str, hosted_hashes: dict[str, str], pending_updates: dict[str, str], print_hosted: bool, dry_run: bool, check: bool, bootstrap_pointer: str | None = None) -> dict[str, Any]:
    changed, should_print = (c := hosted_hashes.get(state_key) != (digest := hashlib.sha256(snippet.encode("utf-8")).hexdigest())), (c or print_hosted)
    pending_updates.__setitem__(state_key, digest) if (not dry_run and not check and changed) else None
    return {"tool": tool_id, "display_name": display_name, "kind": "hosted", "state_key": state_key, "sha256": digest, "status": "changed" if changed else ("printed" if should_print else "unchanged"), "changed": changed, "printed": should_print, **({"snippet": snippet} if should_print else {}), **({"bootstrap_pointer": bootstrap_pointer} if (should_print and bootstrap_pointer is not None) else {})}
def _skip_entry(spec: ToolSpec, scope: str, target: Path, *, status: str, reason: str, guard_reasons: list[str] | None = None) -> dict[str, Any]:
    return {"tool": spec.tool_id, "display_name": spec.display_name, "kind": "local", "scope": scope, "path": str(target), "status": status, "reason": reason, "changed": False, "drifted": False, **({"guard_reasons": list(guard_reasons)} if guard_reasons is not None else {})}
def run_sync_rules(*, tools: Sequence[str] | str | None = None, dry_run: bool = False, check: bool = False, print_hosted: bool = False, force: bool = False, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None, _pending_out: dict[str, str] | None = None, _lock_stack: ExitStack | None = None) -> tuple[dict[str, Any], int]:
    effective_env, project_root = (os.environ if env is None else env), (Path.cwd() if cwd is None else (cwd if cwd.is_absolute() else (Path.cwd() / cwd)))
    resolved_home, (selected_tools, explicit_canonical, explicit_raw) = _resolve_home(home, effective_env), parse_tools_arg(tools)
    audit_reasons, state_path = detect_audit_runner_host(home=resolved_home, env=effective_env), _resolve_state_location(env=effective_env, home=resolved_home)
    claude_dir = _expand_env_dir(r, resolved_home) if ("claude" in selected_tools and (r := str(effective_env.get("CLAUDE_CONFIG_DIR") or "").strip())) else (resolved_home / ".claude")
    codex_dir = _expand_env_dir(r, resolved_home) if ("codex" in selected_tools and (r := str(effective_env.get("CODEX_HOME") or "").strip())) else (resolved_home / ".codex")
    blocked_explicit = bool(audit_reasons and not force and any(t in AUDIT_RUNNER_GUARDED_TOOLS and t in explicit_canonical for t in selected_tools))
    hosted_hashes, pending_updates, drifted_count, results, seen_paths, write_jobs, locked = None, {}, 0, [], set(), [], False
    local_cfgs: Mapping[str, tuple[Path, Path]] = {"antigravity": (resolved_home / ".gemini", resolved_home / ".gemini/config/rules/code-mower-builder.md"), "claude": (claude_dir, claude_dir / "CLAUDE.md"), "codex": (codex_dir, codex_dir / "AGENTS.md")}
    with ExitStack() as local_stack:
        lock_stack = _lock_stack if _lock_stack is not None else local_stack
        def _ensure_lock() -> None:
            nonlocal locked
            locked = (lock_stack.enter_context(_sync_lock(state_path.parent / LOCK_FILENAME)), True)[1] if not locked else True
        def _load_hosted() -> dict[str, str]:
            nonlocal hosted_hashes
            if hosted_hashes is None:
                _ensure_lock() if (not dry_run and not check) else None
                hosted_hashes = _read_hosted_state(state_path, lock=(dry_run or check) and _lstat_or_none(state_path.parent / LOCK_FILENAME) is not None)
            return hosted_hashes
        def _add_local(spec: ToolSpec, scope: str, target: Path) -> None:
            nonlocal drifted_count
            if (key := os.path.abspath(str(target))) not in seen_paths:
                seen_paths.add(key)
                entry, job = _plan_local_target(spec=spec, scope=scope, target=target, dry_run=dry_run, check=check)
                drifted_count += int(bool(entry["drifted"]))
                results.append(entry), (write_jobs.append(job) if job is not None else None)
        for tool_id in selected_tools:
            spec, is_explicit = TOOL_SPECS[tool_id], tool_id in explicit_canonical
            if tool_id in AUDIT_RUNNER_GUARDED_TOOLS and audit_reasons and not force:
                results.append(_skip_entry(spec, "user", local_cfgs[tool_id][1], status="blocked_audit_runner", reason="headless_audit_runner_guard", guard_reasons=audit_reasons))
            elif blocked_explicit:
                results.append({"tool": spec.tool_id, "display_name": spec.display_name, "kind": "hosted", "status": "skipped", "reason": "aborted_audit_runner_guard", "changed": False, "printed": False} if spec.hosted else _skip_entry(spec, "user", local_cfgs[tool_id][1] if tool_id in local_cfgs else (resolved_home / ".grok/RULES.md"), status="skipped", reason="aborted_audit_runner_guard"))
            elif spec.hosted:
                results.append(_process_hosted(tool_id=tool_id, state_key=tool_id, display_name=spec.display_name, snippet=render_hosted_snippet(spec), hosted_hashes=_load_hosted(), pending_updates=pending_updates, print_hosted=print_hosted, dry_run=dry_run, check=check, bootstrap_pointer=render_hosted_bootstrap_pointer(spec)))
            elif tool_id in local_cfgs:
                cfg_dir, target = local_cfgs[tool_id]
                _add_local(spec, "user", (cfg_dir / "AGENTS.override.md") if (tool_id == "codex" and dir_ok and (ov_st := _lstat_or_none(cfg_dir / "AGENTS.override.md")) is not None and (not stat.S_ISREG(ov_st.st_mode) or ov_st.st_size > 0)) else target) if ((dir_ok := _inspect_dir_chain(cfg_dir, label=tool_id)) or is_explicit) else results.append(_skip_entry(spec, "user", target, status="skipped", reason="config_dir_missing"))
            elif tool_id == "grok-build":
                has_user_grok, explicit_grok = _inspect_dir_chain(user_grok := resolved_home / ".grok", label="grok-build"), "grok-build" in explicit_raw
                _add_local(spec, "user", user_grok / "RULES.md") if (has_user_grok or explicit_grok) else results.append(_skip_entry(spec, "user", user_grok / "RULES.md", status="skipped", reason="config_dir_missing"))
                if os.path.abspath(str(project_root)) != os.path.abspath(str(resolved_home)):
                    _add_local(spec, "project", project_root / ".grok/RULES.md") if _inspect_dir_chain(project_root / ".grok", label="grok-build:project") else (_add_local(spec, "project_legacy", project_root / ".cursor" / ("RULES.md" if (_lstat_or_none(project_root / ".cursor/AGENT.md") is None and _lstat_or_none(project_root / ".cursor/RULES.md") is not None) else "AGENT.md")) if _inspect_dir_chain(project_root / ".cursor", label="grok-build:project-legacy") else None)
                results.append(_process_hosted(tool_id="grok-build", state_key="cursor-ui", display_name="Grok Build (formerly Cursor) — Legacy Cursor User Rules UI", snippet=render_evergreen_rules(spec, hosted_heading="Code Mower Global Builder Rules (Grok Build / Legacy Cursor User Rules)"), hosted_hashes=_load_hosted(), pending_updates=pending_updates, print_hosted=print_hosted, dry_run=dry_run, check=check)) if (not has_user_grok and not explicit_grok) else None
        if not dry_run and not check and not blocked_explicit:
            (_ensure_lock(), [_atomic_write_text(t, d, default_mode=0o644, label=lb, max_bytes=MAX_RULE_BYTES, expected_fp=fp, expected_bytes=eb, check_concurrent=True) for t, d, lb, fp, eb in write_jobs]) if write_jobs else None
            (_pending_out.update(pending_updates) if _pending_out is not None else _persist_hosted_updates(state_path, pending_updates, _locked=locked)) if pending_updates else None
    rc = EXIT_ERROR if blocked_explicit else (EXIT_DRIFT if (check and drifted_count > 0) else EXIT_OK)
    return {"schema": SYNC_RULES_SCHEMA, "ok": rc == EXIT_OK, "dry_run": dry_run, "check": check, "force": force, "audit_runner_detected": bool(audit_reasons), "audit_runner_reasons": audit_reasons, "state_path": str(state_path), "drifted_count": drifted_count, "results": results}, rc
def render_sync_summary(payload: Mapping[str, Any]) -> str:
    lines = [f"Notice: self-hosted audit runner detected ({', '.join(payload['audit_runner_reasons'])}); {'overridden via --force' if payload.get('force') else 'guard active (pass --force to override)'}."] if payload.get("audit_runner_detected") else []
    for item in payload.get("results", []):
        if item["kind"] == "local":
            lines.extend([f"[{item['status']}] {item['display_name']} ({item['scope']}): {item['path']}{(' (' + item['reason'] + ')') if item.get('reason') else ''}", *([item["diff"].rstrip("\n")] if item.get("diff") else [])])
            continue
        lines.append(f"[{item['status']}] {item['display_name']} (hosted{(', sha256=' + item['sha256'][:12]) if item.get('sha256') else ''}){(' (' + item['reason'] + ')') if item.get('reason') else ''}")
        if item.get("printed") and item.get("bootstrap_pointer"):
            lines.extend([f"--- Copy into {item['display_name']} (Recommended: Immutable 5-Line Bootstrap Pointer - paste once) ---", item["bootstrap_pointer"].rstrip("\n"), "--- End 5-line bootstrap pointer ---"])
            if (snippet := item.get("snippet")) and "\n## Full Reference Rules" in snippet:
                ref_body = snippet.split("\n## Full Reference Rules", 1)[1].split("\n\n", 1)[-1].rstrip("\n")
                lines.extend([f"--- Optional full reference rules ({item['display_name']} fallback) ---", ref_body, "--- End optional full reference rules ---"])
        elif item.get("printed") and item.get("snippet"):
            lines.extend([f"--- Copy into {item['display_name']} ---", item["snippet"].rstrip("\n"), "--- End snippet ---"])
    return "\n".join(lines) + ("\n" if lines else "")
def add_sync_rules_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tools", action="append", default=None, help="Comma-separated tools (antigravity,claude,codex,grok-build,cursor,grok-bot,muse,devin)."), [parser.add_argument(flag, action="store_true", help=help_txt) for flag, help_txt in (("--dry-run", "Print unified diffs without modifying files or state."), ("--check", "Exit non-zero if any managed local rule file has drifted."), ("--json", "Emit structured JSON output."), ("--print-hosted", "Print copy-paste snippets for hosted/GUI tools even if unchanged."), ("--force", "Override the headless audit-runner safety guard for Claude/Codex."))]
def run_sync_rules_cli(args: argparse.Namespace, *, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> int:
    pending, emitted, sp = {}, [False], _resolve_state_location(env=(eff := os.environ if env is None else env), home=_resolve_home(home, eff))
    with ExitStack() as lock_stack:
        payload, rc = run_sync_rules(tools=args.tools, dry_run=bool(args.dry_run), check=bool(args.check), print_hosted=bool(args.print_hosted), force=bool(args.force), env=env, home=home, cwd=cwd, _pending_out=pending, _lock_stack=lock_stack)
        if args.json:
            existed, prev, persisted = False, {}, False
            try:
                (existed, prev), persisted = (_persist_hosted_updates(sp, pending, _locked=True), True) if pending else ((False, {}), False)
            except AgentSyncError as exc:
                payload, rc = {**payload, "ok": False, "error_code": exc.code, "message": exc.message}, EXIT_ERROR
            try:
                return (print(json.dumps(payload, indent=2, sort_keys=True), flush=True), rc)[1]
            except BaseException:
                with suppress(AgentSyncError):
                    _rollback_hosted_state(sp, existed, prev, pending, _locked=True) if persisted else None
                raise
        emit_text = lambda: (emitted.__setitem__(0, True), print(render_sync_summary(payload), end="", flush=True))  # noqa: E731
        try:
            return (_persist_hosted_updates(sp, pending, before_commit=emit_text, _locked=True) if pending else emit_text(), rc)[1]
        except AgentSyncError as exc:
            return (emit_text() if not emitted[0] else None, print(f"agent error [{exc.code}]: {exc.message}", file=sys.stderr), EXIT_ERROR)[2]
