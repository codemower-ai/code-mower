"""Lifecycle CLI, LaunchAgent management, smoke probes, and self-update for `code-mower worker`."""
from __future__ import annotations

import argparse, http.client, json, os, plistlib, re, secrets, shlex, shutil, socket, stat, subprocess, sys, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any, TextIO
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from . import __version__, file_locks, runners, self_update, worker

SCHEMA_VERSION, LAUNCHAGENT_LABEL, DEFAULT_PLIST_REL, DEFAULT_LOG_DIR_REL = "code_mower.worker_service.v1", "com.codemower.worker", Path("Library/LaunchAgents/com.codemower.worker.plist"), Path(".local/state/code-mower")
DEFAULT_LANES, CLOUD_GATE_URL_ENV_KEY, DEFAULT_AGY_COMMAND = worker.DEFAULT_LANES, "CODE_MOWER_CLOUD_GATE_URL", "agy"
SAFE_IMPORT_ENV_KEYS: frozenset[str] = frozenset().union(*worker._LANE_PROVIDER_ENV_KEYS.values()) | frozenset({"PATH", "GH_TOKEN"})
_DEFAULT_LAUNCHD_PATH, _PID_RE, _RUN_STATE_RE, _NOT_LOADED_RE, _PY_NAME_RE = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", re.compile(r"\bpid\s*=\s*(\d+)\b"), re.compile(r"\bstate\s*=\s*running\b"), re.compile(r"(?:could not find|not found|no such process|not loaded)", re.IGNORECASE), re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", re.IGNORECASE)
_REQUIRED_SESSION_TYPES = ("Aqua", "Background")
_GUI_DOMAIN_UNAVAILABLE_RE = re.compile(r"(?:could not find domain|domain does not support specified action|bootstrap failed:\s*(?:112|113|125)\b)", re.IGNORECASE)
_GUI_IO_ERROR_RE = re.compile(r"(?:input/output error|bootstrap failed:\s*5\b|boot-out failed:\s*5\b)", re.IGNORECASE)
_RAILWAY_NAME_RE, _LAUNCHD_PATH_RE, _LAUNCHD_ARGS_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"), re.compile(r"^\s*path\s*=\s*(.+?)\s*$", re.MULTILINE), re.compile(r"\barguments\s*=\s*\{([^}]*)\}", re.DOTALL)
_SHELL_EXES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_MAX_TOKEN_BYTES, _CLOUD_GATE_HEALTH_SCHEMA, _WORKER_STATUS_SCHEMA = 4096, "code_mower.githubAppHealth.v1", "code_mower.workerStatus.v1"
RunFn = Callable[..., subprocess.CompletedProcess[str]]
HttpGetFn = Callable[[str, Mapping[str, str], float], tuple[int | None, bytes, str | None]]
class WorkerServiceError(RuntimeError): ...
def _req(cond: object, msg: str, val: Any = None) -> Any:
    if not cond: raise WorkerServiceError(msg)  # noqa: E701
    return val
def _home(home: Path | None, env: Mapping[str, str] | None) -> Path:
    try: return _req((h := runners._resolve_home(home, env)) is not None, "unable to resolve home directory", h)  # noqa: E701
    except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _expand(raw: str | Path, *, home: Path) -> Path:
    try: return Path(os.path.abspath(str(runners._expand_path(raw, home=home))))  # noqa: E701
    except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _env_path(env_file: str | Path | None, *, home: Path) -> Path: return _expand(env_file, home=home) if env_file is not None else Path(os.path.abspath(str(home / worker.DEFAULT_WORKER_ENV_REL)))  # noqa: E704
def _plist_path(plist_path: str | Path | None, *, home: Path) -> Path: return _expand(plist_path, home=home) if plist_path is not None else Path(os.path.abspath(str(home / DEFAULT_PLIST_REL)))  # noqa: E704
def _validate_lanes(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None: return list(DEFAULT_LANES)  # noqa: E701
    parts = [p.strip() for p in (raw.split(",") if isinstance(raw, str) else raw) if str(p).strip()]
    try: return _req(bool(ls := list(dict.fromkeys(worker.normalize_lane(str(p)) for p in parts))), f"at least one worker lane is required ({', '.join(DEFAULT_LANES)})", ls)  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _validate_concurrency(raw: int) -> int: return _req(type(raw) is int and 1 <= raw <= worker.MAX_CONCURRENCY, f"concurrency must be between 1 and {worker.MAX_CONCURRENCY}", raw)  # noqa: E704
def _load_env(path: Path, *, require_token: bool = True) -> dict[str, str]:
    try: return worker.load_worker_env(path, env={}, require_token=require_token)  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _resolve_control_plane_url(explicit: str | None, *, existing_env: Mapping[str, str], env: Mapping[str, str], home: Path, allow_insecure_localhost: bool = False) -> str | None:
    cfg_dir = Path(r).expanduser() if (r := str(env.get("CODE_MOWER_CONFIG_DIR") or "").strip()) else (Path(x).expanduser() / "code-mower" if (x := str(env.get("XDG_CONFIG_HOME") or "").strip()) else home / ".config/code-mower")
    fleet_url: str | None = None
    with suppress(OSError, UnicodeDecodeError, ValueError):
        st = os.lstat(cfg_p := cfg_dir / "fleet.json")
        if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode) and st.st_size <= 128 * 1024 and isinstance(d := json.loads(cfg_p.read_text(encoding="utf-8")), Mapping) and isinstance(u := d.get("cloud_gate_url"), str) and u.strip(): fleet_url = u.strip()  # noqa: E701
    raw = next((v.strip() for v in (explicit, existing_env.get(worker.CONTROL_PLANE_URL_ENV_KEY), existing_env.get(CLOUD_GATE_URL_ENV_KEY), env.get(worker.CONTROL_PLANE_URL_ENV_KEY), env.get(CLOUD_GATE_URL_ENV_KEY), fleet_url) if isinstance(v, str) and v.strip()), None)
    if raw is None: return None  # noqa: E701
    try: return worker._validate_control_plane_url(raw, allow_insecure_localhost=allow_insecure_localhost)  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _format_env_line(key: str, value: str) -> str:
    _req(bool(worker._STRICT_ENV_KEY_RE.fullmatch(key)) and isinstance(value, str) and not any(ord(c) < 32 or ord(c) == 127 or c in worker._UNICODE_LINE_SEPS for c in value), f"invalid env entry for {key!r}")
    if value and (value.startswith(('"', "'")) or value.endswith(('"', "'"))):
        if "'" not in value: return f"{key}='{value}'"  # noqa: E701
        if '"' not in value and "\\" not in value: return f'{key}="{value}"'  # noqa: E701
        raise WorkerServiceError(f"unsupported quote characters in value for {key}")
    return f"{key}={value}"
def _assert_safe_dir(path: Path, label: str) -> None:
    st = os.lstat(path)
    _req(not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode), f"refusing symlinked or non-directory {label}: {path}")
    if os.name == "posix": _req(st.st_uid == (os.geteuid() if hasattr(os, "geteuid") else os.getuid()) and (st.st_mode & 0o022) == 0, f"{label} {path} has unsafe ownership or permissions")  # noqa: E701
def _ensure_safe_dir(path: Path, *, mode: int, label: str, anchor: Path | None = None) -> None:
    if anchor is not None:
        with suppress(ValueError):
            cur = anchor
            for part in path.relative_to(anchor).parts:
                if not os.path.lexists(cur := cur / part):
                    try: os.mkdir(cur, mode)  # noqa: E701
                    except FileExistsError: pass  # noqa: E701
                    except OSError as exc: raise WorkerServiceError(f"cannot create {label} {cur}: {exc}") from exc  # noqa: E701
                _assert_safe_dir(cur, label)
            return
    if not os.path.lexists(path):
        try: path.mkdir(parents=True, mode=mode, exist_ok=True); (os.chmod(path, mode) if os.name == "posix" else None)  # noqa: E701, E702
        except OSError as exc: raise WorkerServiceError(f"cannot create {label} {path}: {exc}") from exc  # noqa: E701
    _assert_safe_dir(path, label)
def _write_worker_env_atomic(path: Path, entries: Mapping[str, str], *, home: Path, expected_sig: tuple[int, int, int, int, int] | None) -> None:
    _ensure_safe_dir(path.parent, mode=0o700, label="worker env directory", anchor=home)
    data = ("\n".join(_format_env_line(k, entries[k]) for k in sorted(entries)) + "\n").encode("utf-8")
    _req(len(data) <= worker.MAX_WORKER_ENV_BYTES, f"worker.env exceeds maximum size ({worker.MAX_WORKER_ENV_BYTES} bytes)")
    try: runners._atomic_write_secret_env(path, data, expected_sig=expected_sig)  # noqa: E701
    except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
def _write_plist_atomic(path: Path, payload: Mapping[str, Any], *, home: Path, mode: int = 0o644) -> None:
    _ensure_safe_dir(path.parent, mode=0o755, label="LaunchAgents directory", anchor=home)
    data, dir_fd = plistlib.dumps(dict(payload), fmt=plistlib.FMT_XML, sort_keys=True), (runners._open_safe_dir(path.parent, "LaunchAgents directory") if os.name == "posix" else None)
    flags, fd, tmp_name = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), None, None
    try:
        for _ in range(8):
            cand = f".{path.name}.tmp.{secrets.token_hex(8)}"
            try: fd, tmp_name = (os.open(cand, flags, mode, dir_fd=dir_fd) if dir_fd is not None else os.open(path.parent / cand, flags, mode)), cand; break  # noqa: E701, E702
            except FileExistsError: continue  # noqa: E701
        _req(fd is not None and tmp_name is not None, f"failed to allocate temporary plist for {path}")
        if os.name == "posix": os.fchmod(fd, mode)  # noqa: E701
        with os.fdopen(fd, "wb") as fh: fd = None; fh.write(data); fh.flush(); os.fsync(fh.fileno())  # noqa: E701, E702
        now_st = None
        with suppress(FileNotFoundError): now_st = os.lstat(path.name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(path)  # noqa: E701
        if now_st is not None: _req(not stat.S_ISLNK(now_st.st_mode) and stat.S_ISREG(now_st.st_mode), f"refusing symlinked or non-regular plist: {path}")  # noqa: E701
        if dir_fd is not None:
            os.replace(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd); tmp_name = None  # noqa: E702
            with suppress(OSError): os.fsync(dir_fd)  # noqa: E701
        else: os.replace(path.parent / tmp_name, path); tmp_name = None  # noqa: E701, E702
    except (OSError, runners.RunnerError, WorkerServiceError) as exc:
        with suppress(OSError):
            if fd is not None: os.close(fd)  # noqa: E701
            if tmp_name is not None: os.unlink(tmp_name, dir_fd=dir_fd) if dir_fd is not None else os.unlink(path.parent / tmp_name)  # noqa: E701
        if isinstance(exc, WorkerServiceError): raise  # noqa: E701
        raise WorkerServiceError(f"failed to write plist {path}: {exc}") from exc
    finally:
        if dir_fd is not None:
            with suppress(OSError): os.close(dir_fd)  # noqa: E701
def _run_cmd(argv: Sequence[str], *, run: RunFn, timeout: float = 15.0, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try: return run(list(argv), shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, **({"env": dict(env)} if env is not None else {}))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: raise WorkerServiceError(f"command failed ({argv[0]}): {exc}") from exc  # noqa: E701
def _launchd_uid() -> int: return os.getuid() if hasattr(os, "getuid") else 0  # noqa: E704
def _launchd_domain() -> str: return f"gui/{_launchd_uid()}"  # noqa: E704
def _launchd_domains() -> tuple[str, str]: uid = _launchd_uid(); return (f"gui/{uid}", f"user/{uid}")  # noqa: E702, E704
def _is_gui_domain_unavailable(proc: subprocess.CompletedProcess[str], *, gui_domain: str | None = None, run: RunFn | None = None) -> bool:
    detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
    if not (proc.returncode in {5, 112, 113, 125} or _GUI_DOMAIN_UNAVAILABLE_RE.search(detail) or _GUI_IO_ERROR_RE.search(detail)): return False  # noqa: E701
    if run is None or gui_domain is None: return True  # noqa: E701
    probe = _run_cmd(["launchctl", "print", gui_domain], run=run)
    if probe.returncode == 0: return False  # noqa: E701
    probe_detail = f"{probe.stderr or ''}\n{probe.stdout or ''}".strip()
    return probe.returncode in {112, 113, 125} or bool(_GUI_DOMAIN_UNAVAILABLE_RE.search(probe_detail))
_DAEMON_VALUE_FLAGS, _DAEMON_BOOL_FLAGS = frozenset({"--control-plane-url", "--env-file", "--worker-id", "--lanes", "--concurrency", "--wait-seconds", "--heartbeat-interval", "--job-timeout", "--mirrors-dir"}), frozenset({"--allow-insecure-localhost"})
def _plist_flag(argv: Sequence[Any], flag: str) -> str | None: return next((argv[i + 1] if argv[i] == flag else argv[i][len(flag) + 1:] for i in range(len(argv) - 1, -1, -1) if isinstance(argv[i], str) and ((argv[i] == flag and i + 1 < len(argv) and isinstance(argv[i + 1], str)) or argv[i].startswith(f"{flag}="))), None)  # noqa: E704
def _assert_distinct_paths(a: Path, *others: Path) -> None: _req(all(a != b and os.path.realpath(a) != os.path.realpath(b) for b in others), "plist path and worker.env path must be distinct")  # noqa: E704
def _load_owned_plist(path: Path, verb: str) -> dict[str, Any]:
    _, pl_dict, pl_err = runners._load_plist_checked(path)
    return _req(pl_err is None and isinstance(pl_dict, Mapping) and pl_dict.get("Label") == LAUNCHAGENT_LABEL, pl_err or f"refusing to {verb} non-worker LaunchAgent file: {path}", pl_dict)
def _is_worker_prog(prog: Any) -> bool:
    if not (isinstance(prog, list) and prog and all(isinstance(x, str) and x.strip() for x in prog) and os.path.isabs(prog[0]) and _PY_NAME_RE.fullmatch(Path(prog[0]).name)): return False  # noqa: E701
    if (idx := 3 if prog[1:3] == ["-m", "code_mower.worker"] else (4 if prog[1:4] == ["-P", "-m", "code_mower.worker"] else -1)) < 0: return False  # noqa: E701
    seen: set[str] = set()
    while idx < len(prog):
        if (tok := prog[idx]) in _DAEMON_BOOL_FLAGS and tok not in seen: seen.add(tok); idx += 1  # noqa: E701, E702
        elif tok in _DAEMON_VALUE_FLAGS and tok not in seen and idx + 1 < len(prog) and not prog[idx + 1].startswith("-"): seen.add(tok); idx += 2  # noqa: E701, E702
        elif "=" in tok and (k := tok.split("=", 1))[0] in _DAEMON_VALUE_FLAGS and k[0] not in seen and k[1].strip(): seen.add(k[0]); idx += 1  # noqa: E701, E702
        else: return False  # noqa: E701
    return True
def _bootout_checked(target: str, *, run: RunFn) -> bool:
    proc = _run_cmd(["launchctl", "bootout", target], run=run)
    if proc.returncode == 0: return True  # noqa: E701
    detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
    if proc.returncode in {3, 113} or _NOT_LOADED_RE.search(detail): return False  # noqa: E701
    if target.startswith("gui/") and _is_gui_domain_unavailable(proc, gui_domain=target.rsplit("/", 1)[0], run=run): return False  # noqa: E701
    raise WorkerServiceError(f"launchctl bootout failed (exit {proc.returncode}): {detail or 'unknown error'}")
def _bootout_all_domains(*, run: RunFn, wait: bool = False) -> None:
    for domain in _launchd_domains():
        target = f"{domain}/{LAUNCHAGENT_LABEL}"
        if _bootout_checked(target, run=run) and wait: _req(_wait_until_unloaded(target, run=run), f"LaunchAgent {LAUNCHAGENT_LABEL} is still loaded after bootout; refusing to bootstrap")  # noqa: E701
def _ensure_plist_session_types(plist_path: Path, pl_dict: Mapping[str, Any], *, home: Path) -> None:
    cur = pl_dict.get("LimitLoadToSessionType")
    cur_list = [cur] if isinstance(cur, str) else ([s for s in cur if isinstance(s, str)] if isinstance(cur, list) else [])
    if all(t in cur_list for t in _REQUIRED_SESSION_TYPES): return  # noqa: E701
    mode = (stat.S_IMODE(os.lstat(plist_path).st_mode) & 0o644) | 0o600 if os.name == "posix" and os.path.lexists(plist_path) else 0o644
    _write_plist_atomic(plist_path, {**pl_dict, "LimitLoadToSessionType": list(dict.fromkeys([*cur_list, *_REQUIRED_SESSION_TYPES]))}, home=home, mode=mode)
def _bootstrap_with_fallback(plist_path: Path, *, run: RunFn, verb: str = "bootstrap", pl_dict: Mapping[str, Any] | None = None, home: Path | None = None) -> str:
    gui_domain, user_domain = _launchd_domains()
    proc = _run_cmd(["launchctl", "bootstrap", gui_domain, str(plist_path)], run=run)
    if proc.returncode == 0: return gui_domain  # noqa: E701
    detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
    if _is_gui_domain_unavailable(proc, gui_domain=gui_domain, run=run):
        if pl_dict is not None and home is not None: _ensure_plist_session_types(plist_path, pl_dict, home=home)  # noqa: E701
        fb = _run_cmd(["launchctl", "bootstrap", user_domain, str(plist_path)], run=run)
        if fb.returncode == 0: return user_domain  # noqa: E701
        fb_detail = f"{fb.stderr or ''}\n{fb.stdout or ''}".strip()
        raise WorkerServiceError(f"launchctl {verb} failed in {gui_domain} (exit {proc.returncode}: {detail or 'unknown error'}) and {user_domain} (exit {fb.returncode}: {fb_detail or 'unknown error'})")
    raise WorkerServiceError(f"launchctl {verb} failed (exit {proc.returncode}): {detail or 'unknown error'}")
def _wait_until_unloaded(target: str, *, run: RunFn, timeout: float = 5.0, interval: float = 0.2) -> bool:
    deadline, step = time.monotonic() + max(0.0, timeout), max(0.0, interval)
    while True:
        proc = _run_cmd(["launchctl", "print", target], run=run)
        if proc.returncode != 0:
            detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
            if proc.returncode in {3, 113} or _NOT_LOADED_RE.search(detail): return True  # noqa: E701
            raise WorkerServiceError(f"launchctl print failed (exit {proc.returncode}): {detail or 'unknown error'}")
        if (rem := deadline - time.monotonic()) <= 0: return False  # noqa: E701
        time.sleep(min(step, rem))
def _resolve_launchd_path(parsed_env: Mapping[str, str], *, eff_env: Mapping[str, str], home: Path) -> str:
    raw = [*(p for p in str(parsed_env.get("PATH") or "").split(os.pathsep) if p), "/opt/homebrew/bin", os.path.abspath(str(home / ".local/bin")), "/usr/local/bin", *(p for p in str(eff_env.get("PATH") or "").split(os.pathsep) if p), *_DEFAULT_LAUNCHD_PATH.split(":")]
    return os.pathsep.join(dict.fromkeys(p for p in raw if os.path.isabs(p) and not any(ord(c) < 32 or ord(c) == 127 for c in p)))
def _run_remote(host: str, argv: Sequence[str], *, run: RunFn, extras: Mapping[str, str | Path | None] | None = None, timeout: float = runners.SSH_TIMEOUT, expected_action: str) -> dict[str, Any]:
    try: payload = runners._run_ssh_json(host, argv, run=run, extras=extras, timeout=timeout)  # noqa: E701
    except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    return _req(isinstance(payload, dict) and payload.get("action") == expected_action and isinstance(payload.get("ok"), bool), f"malformed remote {expected_action} response from {host}", payload)
def run_worker_service_install(*, env_file: str | Path | None = None, control_plane_url: str | None = None, lanes: str | Sequence[str] | None = None, concurrency: int = worker.DEFAULT_CONCURRENCY, plist_path: str | Path | None = None, python_exe: str | Path | None = None, no_launchctl: bool = False, allow_insecure_localhost: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    eff_env, base_home, runner = (os.environ if env is None else env), _home(home, env), (subprocess.run if run is None else run)
    target_env, target_plist = _env_path(env_file, home=base_home), _plist_path(plist_path, home=base_home)
    _assert_distinct_paths(target_plist, target_env, _env_path(None, home=base_home))
    if os.path.lexists(target_plist): _load_owned_plist(target_plist, "overwrite")  # noqa: E701
    _req(os.path.lexists(target_env), f"worker.env not found: {target_env} (run `code-mower worker init --apply` first)")
    parsed_env, valid_lanes, valid_conc = _load_env(target_env), _validate_lanes(lanes), _validate_concurrency(concurrency)
    resolved_url = _req(bool(u := _resolve_control_plane_url(control_plane_url, existing_env=parsed_env, env=eff_env, home=base_home, allow_insecure_localhost=allow_insecure_localhost)), "control-plane URL is required (pass --control-plane-url or set CODE_MOWER_CLOUD_GATE_URL)", u)
    exe = _req(bool(x := (str(_expand(python_exe, home=base_home)) if python_exe is not None else os.path.abspath(sys.executable))) and not any(ord(c) < 32 or ord(c) == 127 for c in x), f"invalid python executable: {python_exe!r}", x)
    log_dir = Path(os.path.abspath(str(base_home / DEFAULT_LOG_DIR_REL)))
    _ensure_safe_dir(log_dir, mode=0o700, label="worker log directory", anchor=base_home)
    path_env = _resolve_launchd_path(parsed_env, eff_env=eff_env, home=base_home)
    prog_args = [exe, "-P", "-m", "code_mower.worker", "--env-file", str(target_env), "--lanes", ",".join(valid_lanes), "--concurrency", str(valid_conc), "--control-plane-url", resolved_url, *(["--allow-insecure-localhost"] if allow_insecure_localhost and resolved_url.startswith("http://") else [])]
    # Omit SessionCreate so GUI LaunchAgents retain Keychain access; include Aqua+Background so launchd allows both gui/<uid> and headless user/<uid> bootstrap (install/restart/remove bootout both domains).
    _write_plist_atomic(target_plist, {"Label": LAUNCHAGENT_LABEL, "LimitLoadToSessionType": ["Aqua", "Background"], "ProgramArguments": prog_args, "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": str(log_dir / "worker.out.log"), "StandardErrorPath": str(log_dir / "worker.err.log"), "EnvironmentVariables": {"PATH": path_env}}, home=base_home)
    launchctl_applied, launchd_domain = False, None
    if sys.platform == "darwin" and not no_launchctl:
        _bootout_all_domains(run=runner, wait=True)
        launchd_domain = _bootstrap_with_fallback(target_plist, run=runner, verb="bootstrap")
        launchctl_applied = True
    return {"schema_version": SCHEMA_VERSION, "action": "service.install", "ok": True, "host": "local", "label": LAUNCHAGENT_LABEL, "plist_path": str(target_plist), "env_file": str(target_env), "lanes": valid_lanes, "concurrency": valid_conc, "control_plane_url": resolved_url, "launchctl_applied": launchctl_applied, "launchd_domain": launchd_domain, "version": __version__}
def run_worker_service_status(*, env_file: str | Path | None = None, plist_path: str | Path | None = None, host: str | None = None, no_launchctl: bool = False, check_control_plane: bool = False, control_plane_url: str | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, http_get: HttpGetFn | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None:
        try: safe_rem_url = worker._validate_control_plane_url(str(control_plane_url), allow_insecure_localhost=False) if control_plane_url is not None else None  # noqa: E701
        except (worker.WorkerError, ValueError) as exc: raise WorkerServiceError(f"invalid --control-plane-url: {exc}") from exc  # noqa: E701
        return _run_remote(host, ["code-mower", "worker", "service", "status", "--json", *(["--no-launchctl"] if no_launchctl else []), *(["--check-control-plane"] if check_control_plane else [])], run=runner, extras={"--env-file": env_file, "--plist-path": plist_path, "--control-plane-url": safe_rem_url}, timeout=(runners.SSH_TIMEOUT + 2 * worker.DEFAULT_HTTP_TIMEOUT_SECONDS + 10.0) if check_control_plane else runners.SSH_TIMEOUT, expected_action="service.status")
    base_home = _home(home, env)
    target_plist, issues = _plist_path(plist_path, home=base_home), []
    plist_exists, plist_ok, session_create, plist_lanes, plist_conc, plist_url, safe_url, plist_env_arg, daemon_py, daemon_ver, prog = os.path.lexists(target_plist), False, False, None, None, None, None, None, None, None, []
    if plist_exists:
        _, pl, pl_err = runners._load_plist_checked(target_plist)
        if pl_err or pl is None: issues.append(pl_err or f"unreadable plist: {target_plist}")  # noqa: E701
        else:
            session_create = pl.get("SessionCreate") is True
            if session_create: issues.append("LaunchAgent plist sets SessionCreate=true (blocks macOS Keychain)")  # noqa: E701
            if pl.get("Label") != LAUNCHAGENT_LABEL: issues.append(f"LaunchAgent plist Label mismatch (expected {LAUNCHAGENT_LABEL})")  # noqa: E701
            if pl.get("Program") is not None: issues.append("LaunchAgent plist must not set Program (overrides ProgramArguments[0])")  # noqa: E701
            prog = pl.get("ProgramArguments") if _is_worker_prog(pl.get("ProgramArguments")) else []
            if not prog: issues.append("LaunchAgent plist ProgramArguments does not invoke `code_mower.worker`")  # noqa: E701
            daemon_py, plist_env_arg, plist_url = (prog[0] if prog else None), _plist_flag(prog, "--env-file"), _plist_flag(prog, "--control-plane-url")
            if raw_l := _plist_flag(prog, "--lanes"):
                try: plist_lanes = _validate_lanes(raw_l)  # noqa: E701
                except WorkerServiceError as exc: issues.append(str(exc))  # noqa: E701
            if raw_c := _plist_flag(prog, "--concurrency"):
                try: plist_conc = _validate_concurrency(int(raw_c))  # noqa: E701
                except (ValueError, WorkerServiceError): issues.append(f"invalid --concurrency in LaunchAgent plist: {raw_c!r}")  # noqa: E701
            if daemon_py and (daemon_ver := runners._probe_python_version(Path(daemon_py), run=runner, env=env)) is None: issues.append(f"configured worker interpreter ({daemon_py}) does not have code-mower installed")  # noqa: E701
            plist_ok = not issues
    else: issues.append(f"LaunchAgent plist not found: {target_plist}")  # noqa: E701
    target_env = _env_path(env_file if env_file is not None else plist_env_arg, home=base_home)
    env_exists, env_ok, token_present, env_keys, parsed_env = os.path.lexists(target_env), False, False, [], {}
    if env_exists:
        try: parsed_env = worker.load_worker_env(target_env, env={}, require_token=True); env_ok, token_present, env_keys = True, True, sorted(parsed_env)  # noqa: E701, E702
        except worker.WorkerError as exc: issues.append(str(exc))  # noqa: E701
    else: issues.append(f"worker.env not found: {target_env}")  # noqa: E701
    allow_loc, cp_url_conflict, env_cp_ok = ("--allow-insecure-localhost" in prog), False, False
    if plist_exists and prog:
        env_cp_raw = parsed_env.get(worker.CONTROL_PLANE_URL_ENV_KEY)
        eff_url = plist_url or env_cp_raw
        try:
            safe_url = worker._validate_control_plane_url(str(eff_url or ""), allow_insecure_localhost=allow_loc)
            try:
                env_cp_val = worker._validate_control_plane_url(env_cp_raw.strip(), allow_insecure_localhost=allow_loc) if isinstance(env_cp_raw, str) and env_cp_raw.strip() else None
                env_cg_raw = parsed_env.get(CLOUD_GATE_URL_ENV_KEY)
                env_cg_val = worker._validate_control_plane_url(env_cg_raw.strip(), allow_insecure_localhost=allow_loc) if isinstance(env_cg_raw, str) and env_cg_raw.strip() else None
                cp_url_conflict = any(u != safe_url for u in (env_cp_val, env_cg_val) if u is not None)
                env_cp_ok = env_cp_val == safe_url
            except (worker.WorkerError, ValueError): cp_url_conflict = True  # noqa: E701
        except (worker.WorkerError, ValueError) as exc: issues.append(f"LaunchAgent control-plane URL invalid: {exc}")  # noqa: E701
    launchctl_checked, loaded, running, pid, launchd_domain = False, None, None, None, None
    if sys.platform == "darwin" and not no_launchctl:
        launchctl_checked, loaded_domains, probe_errors = True, [], []
        for domain in _launchd_domains():
            proc = _run_cmd(["launchctl", "print", f"{domain}/{LAUNCHAGENT_LABEL}"], run=runner)
            if proc.returncode == 0:
                out = proc.stdout or ""
                d_pid = int(m.group(1)) if (m := _PID_RE.search(out)) else None
                loaded_domains.append((domain, bool(_RUN_STATE_RE.search(out) or d_pid is not None), d_pid))
                continue
            detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
            clean_absent = proc.returncode in {3, 112, 113, 125} or bool(_NOT_LOADED_RE.search(detail) or _GUI_DOMAIN_UNAVAILABLE_RE.search(detail))
            if not clean_absent and domain.startswith("gui/"): clean_absent = _is_gui_domain_unavailable(proc, gui_domain=domain, run=runner)  # noqa: E701
            if not clean_absent: probe_errors.append(f"launchctl print failed for {domain}/{LAUNCHAGENT_LABEL} (exit {proc.returncode}): {detail or 'unknown error'}")  # noqa: E701
        if loaded_domains:
            launchd_domain, running, pid = loaded_domains[0]
            loaded = True
            if not running: issues.append(f"LaunchAgent {LAUNCHAGENT_LABEL} is loaded but not running")  # noqa: E701
            if len(loaded_domains) > 1: issues.append(f"LaunchAgent {LAUNCHAGENT_LABEL} is loaded in multiple launchd domains ({', '.join(d for d, _, _ in loaded_domains)}); run `code-mower worker service restart` to deduplicate")  # noqa: E701
            issues.extend(probe_errors)
        else:
            loaded, running = False, False
            issues.extend(probe_errors or [f"LaunchAgent {LAUNCHAGENT_LABEL} is not loaded in launchctl"])
    raw_wid = _plist_flag(prog, "--worker-id") if prog else None
    worker_id, cp_rep, cp_auth_ready = ((raw_wid.strip() or None) if isinstance(raw_wid, str) else None) or (f"{(re.sub(r'[^A-Za-z0-9._-]+', '-', socket.gethostname()).strip('.-') or 'worker')[:96]}-{pid}" if pid is not None else None), None, bool(plist_ok and env_ok and token_present and safe_url and not cp_url_conflict and env_cp_ok and os.path.realpath(target_env) == os.path.realpath(_env_path(plist_env_arg, home=base_home)))
    if check_control_plane:
        try: exp_cp_url = worker._validate_control_plane_url(control_plane_url, allow_insecure_localhost=allow_loc) if control_plane_url is not None else None  # noqa: E701
        except (worker.WorkerError, ValueError) as exc: cp_rep = {"ok": False, "error": f"invalid control-plane URL: {exc}"}  # noqa: E701
        else: cp_rep = verify_control_plane_pairing(safe_url, token=parsed_env[worker.WORKER_TOKEN_ENV_KEY], check_auth=True, allow_insecure_localhost=allow_loc, http_get=http_get, worker_id=worker_id) if (cp_auth_ready and (exp_cp_url is None or safe_url == exp_cp_url)) else {"ok": False, "error": "refusing control-plane auth check: invalid worker config or control_plane_url mismatch"}  # noqa: E701
    cp_err = (str((cp_rep["readyz"].get("detail") if (isinstance(cp_rep.get("readyz"), Mapping) and not cp_rep["readyz"].get("ok")) else None) or (cp_rep.get("worker_status") or {}).get("detail") or (cp_rep.get("readyz") or {}).get("detail") or cp_rep.get("error") or "control-plane auth check failed") if (cp_rep is not None and not cp_rep.get("ok")) else None)
    return {"schema_version": SCHEMA_VERSION, "action": "service.status", "ok": cp_rep is None or bool(cp_rep.get("ok")), "healthy": not issues, "host": "local", "label": LAUNCHAGENT_LABEL, "worker_id": worker_id, "version": daemon_ver, "cli_version": __version__, "daemon_python": daemon_py, "plist_path": str(target_plist), "plist_exists": plist_exists, "plist_ok": plist_ok, "session_create": session_create, "lanes": plist_lanes, "concurrency": plist_conc, "control_plane_url": safe_url, "control_plane_auth_ready": cp_auth_ready, **({"control_plane_url_conflict": True} if cp_url_conflict else {}), "env_file": str(target_env), "env_exists": env_exists, "env_ok": env_ok, "token_present": token_present, "env_keys": env_keys, "launchctl_checked": launchctl_checked, "loaded": loaded, "running": running, "pid": pid, "launchd_domain": launchd_domain, **({"control_plane_checked": True, "control_plane_ok": bool(cp_rep.get("ok")), "control_plane": cp_rep, **({"control_plane_error": cp_err} if cp_err else {})} if cp_rep is not None else {}), "issues": issues}
def run_worker_service_restart(*, plist_path: str | Path | None = None, host: str | None = None, no_launchctl: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None: return _run_remote(host, ["code-mower", "worker", "service", "restart", "--json", *(["--no-launchctl"] if no_launchctl else [])], run=runner, extras={"--plist-path": plist_path}, expected_action="service.restart")  # noqa: E701
    base_home = _home(home, env)
    target_plist = _plist_path(plist_path, home=base_home)
    base = {"schema_version": SCHEMA_VERSION, "action": "service.restart", "ok": True, "host": "local", "label": LAUNCHAGENT_LABEL, "plist_path": str(target_plist)}
    if no_launchctl or sys.platform != "darwin": return {**base, "restarted": False, "method": "skipped", "launchd_domain": None}  # noqa: E701
    domains = _launchd_domains()
    for domain in domains:
        if _run_cmd(["launchctl", "kickstart", "-k", f"{domain}/{LAUNCHAGENT_LABEL}"], run=runner).returncode == 0:
            for other in domains:
                if other != domain and _bootout_checked((other_target := f"{other}/{LAUNCHAGENT_LABEL}"), run=runner):
                    _req(_wait_until_unloaded(other_target, run=runner), f"LaunchAgent {LAUNCHAGENT_LABEL} is still loaded in {other} after bootout")
            return {**base, "restarted": True, "method": "kickstart", "launchd_domain": domain}
    pl_r = _load_owned_plist(target_plist, "restart")
    _req(pl_r.get("Program") is None and _is_worker_prog(pl_r.get("ProgramArguments")), f"LaunchAgent plist invalid for bootstrap fallback: {target_plist}")
    _bootout_all_domains(run=runner, wait=True)
    launchd_domain = _bootstrap_with_fallback(target_plist, run=runner, verb="restart", pl_dict=pl_r, home=base_home)
    return {**base, "restarted": True, "method": "bootstrap", "launchd_domain": launchd_domain}
def run_worker_service_remove(*, env_file: str | Path | None = None, plist_path: str | Path | None = None, remove_env: bool = False, host: str | None = None, no_launchctl: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None: return _run_remote(host, ["code-mower", "worker", "service", "remove", "--json", *(["--remove-env"] if remove_env else []), *(["--no-launchctl"] if no_launchctl else [])], run=runner, extras={"--env-file": env_file, "--plist-path": plist_path}, expected_action="service.remove")  # noqa: E701
    base_home = _home(home, env)
    target_plist = _plist_path(plist_path, home=base_home)
    pl_dict = _load_owned_plist(target_plist, "remove") if os.path.lexists(target_plist) else None
    plist_env_arg = _plist_flag(pl_dict["ProgramArguments"], "--env-file") if (isinstance(pl_dict, Mapping) and pl_dict.get("Program") is None and _is_worker_prog(pl_dict.get("ProgramArguments"))) else None
    if remove_env and env_file is None: _req(plist_env_arg is not None, "refusing --remove-env without explicit --env-file when plist is missing, unreadable, or omits --env-file")  # noqa: E701
    target_env = _env_path(env_file if env_file is not None else plist_env_arg, home=base_home)
    if remove_env and env_file is not None and plist_env_arg is not None: _req(os.path.realpath(target_env) == os.path.realpath(_env_path(plist_env_arg, home=base_home)), "explicit --env-file does not match LaunchAgent plist --env-file")  # noqa: E701
    _assert_distinct_paths(target_plist, target_env, _env_path(None, home=base_home))
    if remove_env and os.path.lexists(target_env): _load_env(target_env, require_token=True)  # noqa: E701
    if sys.platform == "darwin" and not no_launchctl: _bootout_all_domains(run=runner, wait=False)  # noqa: E701
    removed = {"plist": False, "worker.env": False}
    for path, active, label in ((target_plist, True, "plist"), (target_env, remove_env, "worker.env")):
        if active and os.path.lexists(path):
            _req(not path.parent.is_symlink() and not stat.S_ISLNK((st := os.lstat(path)).st_mode) and stat.S_ISREG(st.st_mode), f"refusing to remove symlinked or non-regular {label}: {path}")
            try: os.unlink(path); removed[label] = True  # noqa: E701, E702
            except OSError as exc: raise WorkerServiceError(f"failed to remove {label} {path}: {exc}") from exc  # noqa: E701
    return {"schema_version": SCHEMA_VERSION, "action": "service.remove", "ok": True, "host": "local", "label": LAUNCHAGENT_LABEL, "plist_path": str(target_plist), "plist_removed": removed["plist"], "env_file": str(target_env), "env_removed": removed["worker.env"]}
def _smoke_check_antigravity(env_map: Mapping[str, str], *, run: RunFn, timeout: float, source_home: Path | None) -> dict[str, Any]:
    def _body(tmp_root: Path, started: float) -> dict[str, Any]:
        if not worker.allow_ambient_antigravity_home(env_map):
            return runners._smoke_result("antigravity", "auth_error", f"set {worker.AMBIENT_ANTIGRAVITY_HOME_ENV_KEY}=1 in worker.env to allow Antigravity ambient HOME auth", started, isolated_home="ephemeral")
        deadline, home_mode, tmp_dir = started + timeout, "ambient", tmp_root / "tmp"
        try:
            tmp_dir.mkdir(mode=0o700, exist_ok=True)
            if os.name == "posix": os.chmod(tmp_dir, 0o700)  # noqa: E701
        except OSError: return runners._smoke_result("antigravity", "error", "antigravity smoke temp directory setup failed", started, isolated_home=home_mode)  # noqa: E701
        ambient_home = str(source_home if source_home is not None else Path.home())
        agy_keys = (runners._SMOKE_BASE_ENV_KEYS | worker._LANE_PROVIDER_ENV_KEYS["antigravity"]) - {"GITHUB_TOKEN", "GH_TOKEN"}
        child_env = {**{k: v for k, v in env_map.items() if k in agy_keys}, "HOME": ambient_home, "TMPDIR": str(tmp_dir), "TEMP": str(tmp_dir), "TMP": str(tmp_dir)}
        if os.name != "posix": child_env["USERPROFILE"] = ambient_home  # noqa: E701
        for k in (worker.WORKER_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN"): child_env.pop(k, None)  # noqa: E701
        cmd = str(child_env.get("ANTIGRAVITY_CLI_COMMAND") or DEFAULT_AGY_COMMAND).strip() or DEFAULT_AGY_COMMAND
        if any(c.isspace() or ord(c) < 32 for c in cmd): return runners._smoke_result("antigravity", "error", "invalid ANTIGRAVITY_CLI_COMMAND", started, isolated_home=home_mode)  # noqa: E701
        v_proc, err = runners._exec_smoke_cmd("antigravity", [cmd, "--version"], run=run, timeout=(vt := min(10.0, timeout)), env=child_env, cwd=child_env["TMPDIR"], started=started, isolated_home=home_mode, timeout_label=vt)
        if err is not None or v_proc is None: return err or runners._smoke_result("antigravity", "error", "antigravity --version failed", started, isolated_home=home_mode)  # noqa: E701
        if v_proc.returncode != 0: return runners._smoke_result("antigravity", "auth_error" if runners._is_auth_error_text(f"{v_proc.stdout or ''}\n{v_proc.stderr or ''}") else "error", f"antigravity --version failed (exit {v_proc.returncode})", started, isolated_home=home_mode, exit_code=v_proc.returncode)  # noqa: E701
        ver = m.group(1) if (m := runners._CLI_VERSION_RE.search(v_proc.stdout or "")) else None
        if (rem := deadline - time.monotonic()) <= 0: return runners._smoke_result("antigravity", "timeout", f"antigravity smoke probe timed out after {timeout:g}s", started, isolated_home=home_mode, version=ver)  # noqa: E701
        model = str(child_env.get("CODE_MOWER_ANTIGRAVITY_MODEL") or child_env.get("ANTIGRAVITY_MODEL") or "").strip()
        proc, err = runners._exec_smoke_cmd("antigravity", [cmd, "--sandbox", "--new-project", "--output-format", "json", "--print-timeout", f"{max(5, int(rem))}s", *(["--model", model] if model else []), "--print", "Reply with exactly: ok"], run=run, timeout=rem, env=child_env, cwd=child_env["TMPDIR"], started=started, isolated_home=home_mode, timeout_label=timeout, version=ver)
        if err is not None or proc is None: return err or runners._smoke_result("antigravity", "error", "antigravity smoke probe failed", started, isolated_home=home_mode, version=ver)  # noqa: E701
        parsed = None
        with suppress(ValueError, TypeError): parsed = json.loads(proc.stdout or "")  # noqa: E701
        if proc.returncode == 0 and isinstance(parsed, Mapping) and not bool(parsed.get("is_error")) and (parsed.get("status") is None or str(parsed.get("status")).strip().upper() == "SUCCESS") and str(parsed.get("result") or parsed.get("response") or "").strip().rstrip(".!").lower() == "ok": return runners._smoke_result("antigravity", "ok", f"antigravity smoke probe succeeded{f' (v{ver})' if ver else ''}", started, isolated_home=home_mode, exit_code=0, version=ver)  # noqa: E701
        st = "auth_error" if runners._is_auth_error_text(f"{proc.stdout or ''}\n{proc.stderr or ''}") else "error"
        return runners._smoke_result("antigravity", st, f"antigravity {'authentication' if st == 'auth_error' else 'smoke probe'} failed (exit {proc.returncode})", started, isolated_home=home_mode, exit_code=proc.returncode, version=ver)
    return runners._run_with_smoke_tmp("antigravity", _body)
def run_worker_smoke(*, lanes: str | Sequence[str] | None = None, env_file: str | Path | None = None, host: str | None = None, timeout: float = runners.DEFAULT_SMOKE_TIMEOUT, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    try: valid_timeout = runners.validate_smoke_timeout(timeout)  # noqa: E701
    except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    if host is not None:
        exp_lanes = _validate_lanes(lanes) if lanes is not None else None
        payload = _run_remote(host, ["code-mower", "worker", "smoke", "--json", "--timeout", f"{valid_timeout:g}", *(["--lanes", ",".join(exp_lanes)] if exp_lanes is not None else [])], run=runner, extras={"--env-file": env_file}, timeout=max(90.0, runners.SSH_TIMEOUT + len(exp_lanes or worker.LANE_MODULES) * valid_timeout + 30.0), expected_action="smoke")
        if payload.get("ok") is False and isinstance(payload.get("error"), str): return payload  # noqa: E701
        chks = payload.get("checks")
        _req(isinstance(chks, list) and all(isinstance(c, Mapping) and isinstance(c.get("provider"), str) and isinstance(c.get("ok"), bool) and isinstance(c.get("status"), str) for c in chks), f"remote smoke response from {host} is malformed")
        if payload.get("ok") is True: _req(bool(chks) and all(c["ok"] for c in chks) and (exp_lanes is None or {c["provider"] for c in chks} == set(exp_lanes)), f"remote smoke response from {host} reported ok with incomplete or failing lanes")  # noqa: E701
        return payload
    eff_env, base_home = (os.environ if env is None else env), _home(home, env)
    pl_prog = loaded[1]["ProgramArguments"] if ((lanes is None or env_file is None) and (loaded := runners._load_plist(_plist_path(None, home=base_home))) and isinstance(loaded[1].get("ProgramArguments"), list)) else []
    valid_lanes, target_env = _validate_lanes(lanes if lanes is not None else _plist_flag(pl_prog, "--lanes")), _env_path(env_file if env_file is not None else _plist_flag(pl_prog, "--env-file"), home=base_home)
    _req(os.path.lexists(target_env), f"worker.env not found: {target_env}")
    worker_env = _load_env(target_env)
    probe_env = {**{k: v for k, v in eff_env.items() if k in runners._SMOKE_BASE_ENV_KEYS}, **{k: v for k, v in worker_env.items() if k in (SAFE_IMPORT_ENV_KEYS - {"GITHUB_TOKEN", "GH_TOKEN"})}}
    probe_env["PATH"] = _resolve_launchd_path(worker_env, eff_env=eff_env, home=base_home)
    for k in (worker.WORKER_TOKEN_ENV_KEY, "GITHUB_TOKEN", "GH_TOKEN"): probe_env.pop(k, None)  # noqa: E701
    probe_env.setdefault("HOME", str(base_home))
    cli_ovr = {k: v.strip() for k, ek in (("codex", "CODEX_CLI_PATH"), ("claude", "CLAUDE_CLI_PATH")) if isinstance(v := worker_env.get(ek), str) and v.strip()}
    s_run = (lambda a, **kw: runners._run_isolated_subprocess([cli_ovr.get(a[0], a[0]), *a[1:]], timeout=kw["timeout"], env=kw["env"], cwd=kw["cwd"]) if runner is runners._REAL_SUBPROCESS_RUN else runner([cli_ovr.get(a[0], a[0]), *a[1:]] if a else a, **kw)) if cli_ovr else runner
    checks = [runners._smoke_check_claude(probe_env, run=s_run, timeout=valid_timeout) if ln == "claude" else (runners._smoke_check_codex(probe_env, run=s_run, timeout=valid_timeout, source_home=base_home) if ln == "codex" else _smoke_check_antigravity(probe_env, run=runner, timeout=valid_timeout, source_home=base_home)) for ln in valid_lanes]
    passed, by_status = sum(1 for c in checks if c.get("ok")), {}
    for c in checks: by_status[c["status"]] = by_status.get(c["status"], 0) + 1  # noqa: E701
    return {"schema_version": SCHEMA_VERSION, "action": "smoke", "ok": (ok := bool(checks) and passed == len(checks)), "status": "ok" if ok else "failed", "host": "local", "env_file": str(target_env), "lanes": valid_lanes, "checks": checks, "summary": {"total": len(checks), "passed": passed, "failed": len(checks) - passed, "by_status": by_status}}
def run_worker_init(*, control_plane_url: str | None = None, lanes: str | Sequence[str] | None = None, concurrency: int = worker.DEFAULT_CONCURRENCY, env_file: str | Path | None = None, plist_path: str | Path | None = None, import_env: str | Path | None = None, rotate_token: bool = False, apply: bool = False, skip_smoke: bool = False, no_launchctl: bool = False, allow_insecure_localhost: bool = False, python_exe: str | Path | None = None, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    eff_env, base_home, runner = (os.environ if env is None else env), _home(home, env), (subprocess.run if run is None else run)
    valid_lanes, valid_conc = _validate_lanes(lanes), _validate_concurrency(concurrency)
    target_env, target_plist = _env_path(env_file, home=base_home), _plist_path(plist_path, home=base_home)
    _assert_distinct_paths(target_plist, target_env, _env_path(None, home=base_home))
    if os.path.lexists(target_plist): _load_owned_plist(target_plist, "overwrite")  # noqa: E701
    initial_st = os.lstat(target_env) if os.path.lexists(target_env) else None
    if initial_st is not None: _req(not stat.S_ISLNK(initial_st.st_mode) and stat.S_ISREG(initial_st.st_mode), f"refusing symlinked or non-regular worker.env: {target_env}")  # noqa: E701
    existing = _load_env(target_env, require_token=False) if initial_st is not None else {}
    merged = dict(existing)
    if import_env is not None:
        imp_path = _expand(import_env, home=base_home)
        try: imported = runners._parse_strict_shared_env(runners._read_regular_env_bytes(imp_path, "import env file", mode_policy="0600")[0], f"import env {imp_path}")  # noqa: E701
        except runners.RunnerError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
        merged.update({k: v for k, v in imported.items() if k in SAFE_IMPORT_ENV_KEYS and k != worker.WORKER_TOKEN_ENV_KEY})
    resolved_url = _resolve_control_plane_url(control_plane_url, existing_env=merged, env=eff_env, home=base_home, allow_insecure_localhost=allow_insecure_localhost)
    if resolved_url: merged[CLOUD_GATE_URL_ENV_KEY] = merged[worker.CONTROL_PLANE_URL_ENV_KEY] = resolved_url  # noqa: E701
    had_token = bool(existing.get(worker.WORKER_TOKEN_ENV_KEY))
    if had_token and not rotate_token: token_action = "preserved"  # noqa: E701
    else: merged[worker.WORKER_TOKEN_ENV_KEY], token_action = secrets.token_urlsafe(32), ("rotated" if had_token else "generated")  # noqa: E701
    railway_hint = f'railway variables --set "CODE_MOWER_WORKER_TOKEN=$(grep \'^CODE_MOWER_WORKER_TOKEN=\' {shlex.quote(str(target_env))} | cut -d= -f2-)"'
    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "init", "ok": True, "dry_run": not apply, "host": "local", "env_file": str(target_env), "plist_path": str(target_plist), "control_plane_url": resolved_url, "lanes": valid_lanes, "concurrency": valid_conc, "token_action": token_action, "token_stored_in": str(target_env), "env_keys": sorted(merged), "railway_hint": railway_hint}
    if not apply: return report  # noqa: E701
    _req(resolved_url is not None, "control-plane URL is required for --apply (pass --control-plane-url or set CODE_MOWER_CLOUD_GATE_URL)")
    _write_worker_env_atomic(target_env, merged, home=base_home, expected_sig=runners._env_stat_sig(initial_st))
    report["service"] = (svc := run_worker_service_install(env_file=target_env, control_plane_url=resolved_url, lanes=valid_lanes, concurrency=valid_conc, plist_path=target_plist, python_exe=python_exe, no_launchctl=no_launchctl, allow_insecure_localhost=allow_insecure_localhost, run=runner, env=eff_env, home=base_home))
    if not skip_smoke: report["smoke"] = (sm := run_worker_smoke(lanes=valid_lanes, env_file=target_env, run=runner, env=eff_env, home=base_home)); report["ok"] = bool(svc.get("ok") and sm.get("ok"))  # noqa: E701, E702
    return report
def _validate_railway_name(raw: str | None, *, flag: str) -> str | None:
    if raw is None: return None  # noqa: E701
    return _req(isinstance(raw, str) and raw == raw.strip() and bool(_RAILWAY_NAME_RE.fullmatch(raw)), f"invalid {flag} {raw!r}; expected [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}", raw)
def _parse_single_line_token(raw: str, *, label: str) -> str:
    _req(isinstance(raw, str) and len(raw.encode("utf-8")) <= _MAX_TOKEN_BYTES, f"{label} exceeds maximum size ({_MAX_TOKEN_BYTES} bytes)")
    _req("\x00" not in raw and "\r" not in raw and not any(c in worker._UNICODE_LINE_SEPS for c in raw), f"{label} contains forbidden control or line-separator characters")
    line = raw[:-1] if raw.endswith("\n") else raw
    _req("\n" not in line, f"{label} must contain a single non-empty line")
    try: return worker._validate_secret_token(line, label)  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from None  # noqa: E701
def _read_token_file(path: Path) -> str:
    try: raw = worker._read_strict_file_bytes(path, label="token file", max_bytes=_MAX_TOKEN_BYTES, require_0600=True)  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from None  # noqa: E701
    try: text = raw.decode("utf-8")  # noqa: E701
    except UnicodeDecodeError: raise WorkerServiceError(f"token file is not valid UTF-8: {path}") from None  # noqa: E701
    return _parse_single_line_token(text, label="token file")
def _read_token_stdin(stream: TextIO | None) -> str:
    src = sys.stdin if stream is None else stream
    _req(src is not None, "stdin is unavailable for --token-stdin")
    try: raw = src.read(_MAX_TOKEN_BYTES + 1)  # noqa: E701
    except (OSError, UnicodeError) as exc: raise WorkerServiceError(f"unable to read token from stdin: {type(exc).__name__}") from None  # noqa: E701
    _req(isinstance(raw, str) and len(raw) <= _MAX_TOKEN_BYTES, f"token stdin exceeds maximum size ({_MAX_TOKEN_BYTES} bytes)")
    return _parse_single_line_token(raw, label="token stdin")
def _default_http_get(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
    req = urlrequest.Request(url, method="GET", headers=dict(headers))
    try:
        with urlrequest.build_opener(worker._NoRedirectHandler()).open(req, timeout=timeout) as resp:
            status, raw = int(getattr(resp, "status", 200)), resp.read(worker.MAX_RESPONSE_BYTES + 1)
    except urlerror.HTTPError as exc:
        code = int(exc.code)
        with suppress(Exception): exc.close()  # noqa: E701
        return code, b"", None
    except worker.WorkerControlPlaneError as exc: return exc.status_code, b"", str(exc)  # noqa: E701
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc: return None, b"", type(exc).__name__  # noqa: E701
    return (status, b"", f"response exceeded {worker.MAX_RESPONSE_BYTES} bytes") if len(raw) > worker.MAX_RESPONSE_BYTES else (status, raw, None)
def _parse_json_object(raw: bytes) -> dict[str, Any] | None:
    try: parsed = json.loads(raw.decode("utf-8")) if raw.strip() else None  # noqa: E701
    except (UnicodeDecodeError, ValueError): return None  # noqa: E701
    return parsed if isinstance(parsed, dict) else None
def verify_control_plane_pairing(control_plane_url: str, *, token: str | None = None, check_auth: bool = False, allow_insecure_localhost: bool = False, timeout: float = worker.DEFAULT_HTTP_TIMEOUT_SECONDS, http_get: HttpGetFn | None = None, worker_id: str | None = None) -> dict[str, Any]:
    try:
        base_url, valid_timeout = worker._validate_control_plane_url(control_plane_url, allow_insecure_localhost=allow_insecure_localhost), worker._pos_float(timeout, "timeout")
        valid_token = worker._validate_secret_token(str(token or ""), worker.WORKER_TOKEN_ENV_KEY) if check_auth else None
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from None  # noqa: E701
    getter, base_headers = (_default_http_get if http_get is None else http_get), {"Accept": "application/json", "User-Agent": f"code-mower-worker/{__version__}"}
    rz_code, rz_raw, rz_err = getter(f"{base_url}/readyz", base_headers, valid_timeout)
    rz_body = _parse_json_object(rz_raw) if (rz_err is None and rz_code == 200) else None
    rz_schema_ok = rz_body is not None and rz_body.get("schema") == _CLOUD_GATE_HEALTH_SCHEMA
    rz_health = str(rz_body.get("status") or "").strip().lower() if (rz_schema_ok and rz_body is not None) else None
    rz_owner_action = bool(rz_body.get("owner_action")) if (rz_schema_ok and rz_body is not None) else False
    rz_ok = rz_err is None and rz_code == 200 and rz_schema_ok and rz_health == "ok" and not rz_owner_action
    rz_detail = "/readyz healthy (HTTP 200)" if rz_ok else f"/readyz unhealthy ({rz_err or (f'HTTP {rz_code}' if rz_code != 200 else ('invalid Cloud Gate health payload' if not rz_schema_ok else ('owner_action required' if rz_owner_action else f'status={rz_health or "unknown"}')))})"
    rz_wp = rz_body.get("worker_pool") if (rz_schema_ok and rz_body is not None and isinstance(rz_body.get("worker_pool"), Mapping)) else None
    readyz: dict[str, Any] = {"ok": rz_ok, "status": "ok" if rz_ok else ("unreachable" if rz_code is None else "unhealthy"), "http_status": rz_code, "health_status": rz_health, "version": (v.strip() if (rz_schema_ok and rz_body is not None and isinstance(v := rz_body.get("version"), str) and v.strip()) else None), "worker_pool_enabled": rz_wp is not None if (rz_schema_ok and rz_body is not None) else None, "detail": rz_detail}
    worker_status: dict[str, Any] | None = None
    if check_auth:
        if not rz_ok:
            worker_status = {"ok": False, "status": "skipped", "http_status": None, "detail": "skipped /worker/status because /readyz was not healthy"}
        else:
            assert valid_token is not None
            ws_code, ws_raw, ws_err = getter(f"{base_url}/worker/status", {**base_headers, "Authorization": f"Bearer {valid_token}"}, valid_timeout)
            ws_body = _parse_json_object(ws_raw) if (ws_err is None and ws_code == 200) else None
            ws_valid = ws_body is not None and ws_body.get("schema") == _WORKER_STATUS_SCHEMA and isinstance(ws_body.get("workers"), list) and isinstance(ws_body.get("queue"), Mapping)
            if ws_err is None and ws_code == 200 and ws_valid and ws_body is not None:
                norm_wid = worker_id.strip() if isinstance(worker_id, str) and worker_id.strip() else None
                matched = next((w for w in ws_body["workers"] if isinstance(w, Mapping) and w.get("worker_id") == norm_wid and w.get("stale") is False), None) if norm_wid else None
                worker_status = {"ok": True, "status": "ok", "http_status": 200, "online_workers": sum(1 for w in ws_body["workers"] if isinstance(w, Mapping) and w.get("stale") is False), "policy_count": ws_body.get("policy_count") if type(ws_body.get("policy_count")) is int else None, **({"worker_online": matched is not None, "worker_version": matched.get("version") if matched else None, "worker_seen": matched.get("last_seen_at") if matched else None, "worker_lanes": matched.get("lanes") if matched else None, "worker_active_jobs": (matched.get("active_jobs") if type(matched.get("active_jobs")) is int else None) if matched else None} if norm_wid else {}), "detail": "/worker/status authenticated (HTTP 200)"}
            elif ws_code in {401, 403}:
                worker_status = {"ok": False, "status": "auth_mismatch", "http_status": ws_code, "detail": f"control-plane /worker/status rejected worker token (HTTP {ws_code})"}
            elif ws_code == 404:
                worker_status = {"ok": False, "status": "worker_api_disabled", "http_status": 404, "detail": "control-plane /worker/status returned HTTP 404 (worker API disabled or missing state store)"}
            else:
                worker_status = {"ok": False, "status": "unreachable" if ws_code is None else "error", "http_status": ws_code, "detail": f"control-plane /worker/status failed ({ws_err or (f'HTTP {ws_code}' if ws_code != 200 else 'invalid worker status payload')})"}
    return {"ok": bool(readyz["ok"] and (True if worker_status is None else worker_status["ok"])), "readyz": readyz, "worker_status": worker_status}
def _verify_railway_service_matches_url(resolved_url: str, *, service: str, environment: str, run: RunFn, env: Mapping[str, str], timeout: float = 15.0) -> tuple[bool, str]:
    expected_host = (urlparse.urlsplit(resolved_url).hostname or "").strip().lower().rstrip(".")
    if not expected_host: return False, "unable to extract hostname from control-plane URL"  # noqa: E701
    cmd = ["railway", "domain", "list", "--service", service, "--environment", environment, "--json"]
    try: proc = run(cmd, shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return False, f"railway domain list failed ({type(exc).__name__})"  # noqa: E701
    if proc.returncode != 0: return False, f"railway domain list failed for service {service!r} in environment {environment!r} (exit {proc.returncode})"  # noqa: E701
    try: parsed = json.loads(proc.stdout or "")  # noqa: E701
    except ValueError: return False, f"railway domain list returned invalid JSON for service {service!r}"  # noqa: E701
    if not isinstance(parsed, Mapping): return False, f"railway domain list returned unexpected JSON for service {service!r}"  # noqa: E701
    hosts: set[str] = set()
    for key in ("serviceDomains", "customDomains", "service_domains", "custom_domains"):
        entries = parsed.get(key)
        if entries is not None and not isinstance(entries, list): return False, f"railway domain list returned malformed {key} for service {service!r}"  # noqa: E701
        for item in entries or ():
            if isinstance(item, Mapping) and isinstance(d := item.get("domain"), str) and d.strip(): hosts.add(d.strip().lower().rstrip("."))  # noqa: E701
    if expected_host not in hosts: return False, f"Railway service {service!r} ({environment!r}) domains do not match control-plane hostname {expected_host!r}"  # noqa: E701
    return True, expected_host
def _sync_railway_worker_token(cmd: Sequence[str], *, token: str, run: RunFn, env: Mapping[str, str], timeout: float = 30.0) -> dict[str, Any]:
    try: proc = run(list(cmd), shell=False, capture_output=True, text=True, check=False, timeout=timeout, input=token, env=dict(env))  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return {"enabled": True, "applied": False, "ok": False, "command": list(cmd), "error": f"railway CLI failed ({type(exc).__name__})"}  # noqa: E701
    if proc.returncode != 0: return {"enabled": True, "applied": False, "ok": False, "command": list(cmd), "exit_code": proc.returncode, "error": f"railway variable set failed (exit {proc.returncode})"}  # noqa: E701
    return {"enabled": True, "applied": True, "ok": True, "command": list(cmd), "exit_code": 0}
def _is_worker_name(tok: str) -> bool:
    name = Path(tok).name
    return ("code-mower" in name or "code_mower" in name) and "worker" in name
def _tokens_invoke_worker(tokens: Sequence[str]) -> bool:
    non_worker_cm = any(Path(tokens[k]).name == "code-mower" and k + 1 < len(tokens) and not tokens[k + 1].startswith("-") and tokens[k + 1] != "worker" for k in range(len(tokens)))
    for j, tok in enumerate(tokens):
        if _is_worker_prog(list(tokens[j:])) or (not non_worker_cm and _is_worker_name(tok)): return True  # noqa: E701
        if (Path(tok).name == "code-mower" or Path(tok).name.startswith("code-mower@")) and j + 1 < len(tokens) and tokens[j + 1] == "worker": return True  # noqa: E701
        if tok == "-m" and j + 1 < len(tokens) and (tokens[j + 1] == "code_mower.worker" or (tokens[j + 1] in {"code_mower", "code_mower.cli"} and j + 2 < len(tokens) and tokens[j + 2] == "worker")): return True  # noqa: E701
        if tok == "-c" and j + 1 < len(tokens) and "code_mower.worker" in tokens[j + 1]: return True  # noqa: E701
    return False
def _plist_uses_target_env(pl: Mapping[str, Any], *, target_env: Path, target_env_real: str, home: Path) -> bool:
    if pl.get("Label") == LAUNCHAGENT_LABEL: return True  # noqa: E701
    prog_list = pl.get("ProgramArguments") if isinstance(pl.get("ProgramArguments"), list) else []
    prog_strs = [a for a in prog_list if isinstance(a, str)]
    all_prog = [pl["Program"], *prog_strs[1:]] if isinstance(pl.get("Program"), str) else prog_strs
    env_vals = [v for v in pl.get("EnvironmentVariables", {}).values() if isinstance(v, str)] if isinstance(pl.get("EnvironmentVariables"), Mapping) else []
    cands = [str(target_env), target_env_real]
    for p, h in ((target_env, home), (Path(target_env_real), Path(os.path.realpath(home)))):
        with suppress(ValueError): cands.append(f"~/{p.relative_to(h)}")  # noqa: E701
    path_re = re.compile(r"(?:^|[\s='\":,;()|&])(?:" + "|".join(re.escape(p) for p in dict.fromkeys(cands)) + r")(?=$|[\s'\";|&(),])")
    if any(path_re.search(s) for s in (*all_prog, *env_vals)): return True  # noqa: E701
    default_env_real = os.path.realpath(_env_path(None, home=home))
    if not any(Path(a).name in _SHELL_EXES for a in all_prog) and not any(a in {"-c", "-e"} for a in all_prog):
        c_env = _plist_flag(all_prog, "--env-file")
        if c_env is not None:
            if not (os.path.isabs(c_env) or c_env.startswith("~")): return True  # noqa: E701
            return os.path.realpath(_env_path(c_env, home=home)) == target_env_real
        if _tokens_invoke_worker(all_prog) or any(_is_worker_name(a) for a in all_prog):
            return default_env_real == target_env_real
        return False
    flat_items = [(s, s.replace('"', "").replace("'", "").replace("\\", "")) for s in (*all_prog, *env_vals)]
    has_cm = any("code-mower" in f or "code_mower" in f for _, f in flat_items)
    has_dyn = any(c in s for s, _ in flat_items for c in "$`")
    has_unclassified_cm = any("code_mower" in f for _, f in flat_items) or any(not (re.search(r"(?:^|[;&|(\n])\s*(?:(?:then|else|do|exec|(?:[A-Za-z0-9_./~${}+-]*/)?(?:nohup|env(?:\s+-[A-Za-z]+(?:\s+\S+)?)*)|[A-Za-z_][A-Za-z0-9_]*=\S*)\s+)*(?:[A-Za-z0-9_./~${}+-]*/)?\Z", f[:m.start()]) and re.match(r"\s+(?:doctor|status|stats|preflight|fleet|policy|init|upgrade|version|calibration|--version|--help)(?=$|[\s;|&)])", f[m.end():])) for _, f in flat_items for m in re.finditer(r"(?<![A-Za-z0-9_])code-mower(?![A-Za-z0-9_/-])", f))
    return has_cm and (any("worker" in f or "eval" in f for _, f in flat_items) or (has_dyn and has_unclassified_cm))
def _build_railway_hint(railway_cmd: Sequence[str], *, target_env: Path, env_has_active_token: bool, token_file: Path | None) -> str | None:
    if "--service" not in railway_cmd or "--environment" not in railway_cmd: return None  # noqa: E701
    if env_has_active_token: return f"grep '^{worker.WORKER_TOKEN_ENV_KEY}=' {shlex.quote(str(target_env))} | cut -d= -f2- | {shlex.join(railway_cmd)}"  # noqa: E701
    if token_file is not None: return f"{shlex.join(railway_cmd)} < {shlex.quote(str(token_file))}"  # noqa: E701
    return None
def run_worker_pair(*, control_plane_url: str | None = None, lanes: str | Sequence[str] | None = None, concurrency: int = worker.DEFAULT_CONCURRENCY, env_file: str | Path | None = None, plist_path: str | Path | None = None, railway_service: str | None = None, railway_env: str | None = None, sync_railway: bool = False, token_stdin: bool = False, token_file: str | Path | None = None, rotate_token: bool = False, apply: bool = False, skip_smoke: bool = False, no_launchctl: bool = False, allow_insecure_localhost: bool = False, python_exe: str | Path | None = None, timeout: float = worker.DEFAULT_HTTP_TIMEOUT_SECONDS, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, stdin: TextIO | None = None, http_get: HttpGetFn | None = None) -> dict[str, Any]:
    eff_env, base_home, runner = (os.environ if env is None else env), _home(home, env), (subprocess.run if run is None else run)
    valid_lanes, valid_conc = _validate_lanes(lanes), _validate_concurrency(concurrency)
    valid_r_svc, valid_r_env = _validate_railway_name(railway_service, flag="--railway-service"), _validate_railway_name(railway_env, flag="--railway-env")
    if sync_railway: _req(valid_r_svc is not None and valid_r_env is not None, "--sync-railway requires explicit --railway-service and --railway-env")  # noqa: E701
    try: valid_timeout = worker._pos_float(timeout, "timeout")  # noqa: E701
    except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from None  # noqa: E701
    _req(sum(bool(x) for x in (token_stdin, token_file is not None, rotate_token)) <= 1, "pass at most one of --token-stdin, --token-file, or --rotate-token")
    target_env, target_plist, default_plist = _env_path(env_file, home=base_home), _plist_path(plist_path, home=base_home), _plist_path(None, home=base_home)
    _assert_distinct_paths(target_plist, target_env, _env_path(None, home=base_home))
    existing_pl = _load_owned_plist(target_plist, "overwrite") if os.path.lexists(target_plist) else None
    initial_st = os.lstat(target_env) if os.path.lexists(target_env) else None
    if initial_st is not None: _req(not stat.S_ISLNK(initial_st.st_mode) and stat.S_ISREG(initial_st.st_mode), f"refusing symlinked or non-regular worker.env: {target_env}")  # noqa: E701
    existing = _load_env(target_env, require_token=False) if initial_st is not None else {}
    prior_raw_url = str(existing.get(worker.CONTROL_PLANE_URL_ENV_KEY) or existing.get(CLOUD_GATE_URL_ENV_KEY) or "").strip() or None
    merged = dict(existing)
    resolved_url = _resolve_control_plane_url(control_plane_url, existing_env=merged, env=eff_env, home=base_home, allow_insecure_localhost=allow_insecure_localhost)
    if resolved_url: merged[CLOUD_GATE_URL_ENV_KEY] = merged[worker.CONTROL_PLANE_URL_ENV_KEY] = resolved_url  # noqa: E701
    had_token, tok_path = bool(existing.get(worker.WORKER_TOKEN_ENV_KEY)), None
    pl_prog = existing_pl.get("ProgramArguments") if (existing_pl is not None and isinstance(existing_pl.get("ProgramArguments"), list)) else []
    pl_url = (_plist_flag(pl_prog, "--control-plane-url") or "").strip() if existing_pl is not None else ""
    pl_env_matches = existing_pl is not None and os.path.realpath(_env_path(_plist_flag(pl_prog, "--env-file"), home=base_home)) == os.path.realpath(target_env)
    target_pl_real, target_env_real, default_pl_real = os.path.realpath(target_plist), os.path.realpath(target_env), os.path.realpath(default_plist)
    if resolved_url is not None and prior_raw_url is not None and prior_raw_url.rstrip("/") != resolved_url:
        raise WorkerServiceError(f"existing {target_env} is configured for a different control-plane URL; pass a distinct --env-file or remove that worker.env first")
    if resolved_url is not None and had_token and prior_raw_url is None and not (pl_env_matches and pl_url and pl_url.rstrip("/") == resolved_url):
        raise WorkerServiceError(f"existing {target_env} contains a worker token without a recorded control-plane URL; pass a distinct --env-file or remove that worker.env first")
    if default_pl_real != target_pl_real and os.path.lexists(default_plist):
        _, def_pl, def_err = runners._load_plist_checked(default_plist)
        _req(def_err is None and isinstance(def_pl, Mapping), def_err or f"unreadable default LaunchAgent plist: {default_plist}")
        if _plist_uses_target_env(def_pl, target_env=target_env, target_env_real=target_env_real, home=base_home):
            raise WorkerServiceError(f"default LaunchAgent plist ({default_plist}) already uses {LAUNCHAGENT_LABEL} / {target_env}; remove it with `code-mower worker service remove --plist-path {shlex.quote(str(default_plist))}` first")
    if existing_pl is not None and resolved_url is not None and (not pl_url or pl_url.rstrip("/") != resolved_url):
        raise WorkerServiceError(f"existing LaunchAgent plist ({target_plist}) targets a different or unrecorded control-plane URL; remove it with `code-mower worker service remove --plist-path {shlex.quote(str(target_plist))}` first")
    for pl_dir in dict.fromkeys(d for d in (default_plist.parent, target_plist.parent) if os.path.lexists(d) and not os.path.islink(d) and os.path.isdir(d)):
        try: cands = sorted(pl_dir.iterdir())  # noqa: E701
        except OSError as exc: raise WorkerServiceError(f"unable to read LaunchAgents directory {pl_dir}: {exc}") from exc  # noqa: E701
        for cand in cands:
            if cand.suffix != ".plist" or os.path.realpath(cand) in {target_pl_real, default_pl_real}: continue  # noqa: E701
            if cand.is_symlink():
                _req(not cand.name.startswith(LAUNCHAGENT_LABEL), f"refusing symlinked worker LaunchAgent plist: {cand}")
                resolved_cand = Path(os.path.realpath(cand))
                if not resolved_cand.is_file(): continue  # noqa: E701
                _, c_pl, c_err = runners._load_plist_checked(resolved_cand)
            else:
                _, c_pl, c_err = runners._load_plist_checked(cand)
            if c_err is not None or not isinstance(c_pl, Mapping):
                _req(not cand.name.startswith(LAUNCHAGENT_LABEL), c_err or f"unreadable worker LaunchAgent plist: {cand}")
                continue
            if _plist_uses_target_env(c_pl, target_env=target_env, target_env_real=target_env_real, home=base_home):
                raise WorkerServiceError(f"LaunchAgent plist ({cand}) already uses {target_env} or wraps code-mower; remove that LaunchAgent first")
    if apply and initial_st is not None and not pl_env_matches:
        raise WorkerServiceError(f"refusing to overwrite existing unmanaged {target_env} without a matching LaunchAgent plist at {target_plist}; pass a distinct --env-file or remove that worker.env first")
    if apply and sys.platform == "darwin":
        for domain in _launchd_domains():
            proc = _run_cmd(["launchctl", "print", f"{domain}/{LAUNCHAGENT_LABEL}"], run=runner)
            if proc.returncode == 0:
                out = proc.stdout or ""
                m = _LAUNCHD_PATH_RE.search(out)
                loaded_pl = Path(m.group(1).strip()) if m else None
                if loaded_pl is None or os.path.realpath(loaded_pl) != target_pl_real:
                    raise WorkerServiceError(f"LaunchAgent {LAUNCHAGENT_LABEL} is already loaded in {domain} from an unverified or different plist{f' ({loaded_pl})' if loaded_pl else ''}; unload and remove that LaunchAgent first")
                m_args = _LAUNCHD_ARGS_RE.search(out)
                _req(m_args is not None, f"LaunchAgent {LAUNCHAGENT_LABEL} is loaded in {domain} without verifiable arguments; remove it with `code-mower worker service remove --plist-path {shlex.quote(str(target_plist))}` first")
                assert m_args is not None
                l_args = [ln.strip() for ln in m_args.group(1).splitlines() if ln.strip()]
                l_url, l_env = (_plist_flag(l_args, "--control-plane-url") or "").strip(), _plist_flag(l_args, "--env-file")
                if not l_url or (resolved_url is not None and l_url.rstrip("/") != resolved_url) or os.path.realpath(_env_path(l_env, home=base_home)) != target_env_real:
                    raise WorkerServiceError(f"LaunchAgent {LAUNCHAGENT_LABEL} is loaded in {domain} with different arguments; remove it with `code-mower worker service remove --plist-path {shlex.quote(str(target_plist))}` first")
                continue
            detail = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
            clean_absent = proc.returncode in {3, 112, 113, 125} or bool(_NOT_LOADED_RE.search(detail) or _GUI_DOMAIN_UNAVAILABLE_RE.search(detail))
            if not clean_absent and domain.startswith("gui/"): clean_absent = _is_gui_domain_unavailable(proc, gui_domain=domain, run=runner)  # noqa: E701
            _req(clean_absent, f"launchctl print failed for {domain}/{LAUNCHAGENT_LABEL} (exit {proc.returncode}): {detail or 'unknown error'}")
    if token_file is not None:
        tok_path = _expand(token_file, home=base_home)
        _req(os.path.realpath(tok_path) not in {os.path.realpath(target_env), os.path.realpath(target_plist)}, "token file path must be distinct from worker.env and plist path")
        token, token_action = _read_token_file(tok_path), "from_file"
        merged[worker.WORKER_TOKEN_ENV_KEY] = token
    elif token_stdin:
        token, token_action = _read_token_stdin(stdin), "from_stdin"
        merged[worker.WORKER_TOKEN_ENV_KEY] = token
    elif had_token and not rotate_token:
        try: token, token_action = worker._validate_secret_token(existing[worker.WORKER_TOKEN_ENV_KEY], worker.WORKER_TOKEN_ENV_KEY), "preserved"  # noqa: E701
        except worker.WorkerError as exc: raise WorkerServiceError(str(exc)) from None  # noqa: E701
    else:
        token, token_action = secrets.token_urlsafe(32), ("rotated" if had_token else "generated")
        merged[worker.WORKER_TOKEN_ENV_KEY] = token
    railway_cmd = ["railway", "variable", "set", worker.WORKER_TOKEN_ENV_KEY, "--stdin", *(["--service", valid_r_svc] if valid_r_svc else []), *(["--environment", valid_r_env] if valid_r_env else [])]
    railway_hint = _build_railway_hint(railway_cmd, target_env=target_env, env_has_active_token=(token_action == "preserved" and initial_st is not None), token_file=tok_path)
    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "action": "pair", "ok": True, "dry_run": not apply, "paired": False, "host": "local", "env_file": str(target_env), "plist_path": str(target_plist), "control_plane_url": resolved_url, "lanes": valid_lanes, "concurrency": valid_conc, "token_action": token_action, "token_stored_in": str(target_env), "env_keys": sorted(merged), "railway_sync": {"enabled": sync_railway, "applied": False, "command": railway_cmd}, "railway_hint": railway_hint, "control_plane": None}
    if not apply:
        if resolved_url is not None:
            cp = verify_control_plane_pairing(resolved_url, check_auth=False, allow_insecure_localhost=allow_insecure_localhost, timeout=valid_timeout, http_get=http_get)
            report["control_plane"] = cp
            if not cp["ok"]: report.update({"ok": False, "error": cp["readyz"]["detail"], "remediation": "Verify --control-plane-url and Cloud Gate health before running with --apply."})  # noqa: E701
        return report
    _req(resolved_url is not None, "control-plane URL is required for --apply (pass --control-plane-url or set CODE_MOWER_CLOUD_GATE_URL)")
    env_written, initial_sig, dom_detail = False, runners._env_stat_sig(initial_st), None
    if sync_railway:
        assert valid_r_svc is not None and valid_r_env is not None
        dom_ok, dom_detail = _verify_railway_service_matches_url(resolved_url, service=valid_r_svc, environment=valid_r_env, run=runner, env=eff_env)
        if not dom_ok:
            report.update({"ok": False, "paired": False, "env_written": False, "error": f"refusing --sync-railway: {dom_detail}", "remediation": "Verify --railway-service, --railway-env, and the linked Railway project match --control-plane-url before retrying."})
            return report
    cp = verify_control_plane_pairing(resolved_url, token=token, check_auth=True, allow_insecure_localhost=allow_insecure_localhost, timeout=valid_timeout, http_get=http_get)
    report["control_plane"] = cp
    if sync_railway:
        ws_pre = cp.get("worker_status") or {}
        if cp["ok"]:
            report["railway_sync"] = {"enabled": True, "applied": False, "ok": True, "skipped": "already_paired", "verified_host": dom_detail, "command": railway_cmd}
        elif not cp["readyz"]["ok"]:
            report.update({"ok": False, "paired": False, "env_written": False, "error": cp["readyz"]["detail"], "remediation": "Verify Cloud Gate /readyz health before syncing CODE_MOWER_WORKER_TOKEN to Railway."})
            return report
        elif cp["readyz"].get("worker_pool_enabled") is not True:
            report.update({"ok": False, "paired": False, "env_written": False, "error": "refusing --sync-railway: Cloud Gate /readyz does not report a configured worker state store (worker_pool missing)", "remediation": "Configure the Cloud Gate worker state store (CODE_MOWER_GATE_STATE_DB) on Railway and redeploy before syncing CODE_MOWER_WORKER_TOKEN."})
            return report
        elif not rotate_token:
            report.update({"ok": False, "paired": False, "env_written": False, "railway_hint": None, "error": f"refusing --sync-railway without --rotate-token: Cloud Gate /worker/status did not accept the current token ({ws_pre.get('status') or 'unverified'})", "remediation": "Supply the active Cloud Gate token via --token-file / --token-stdin, or pass --rotate-token --sync-railway --railway-service <svc> --railway-env <env> --apply to explicitly write or rotate CODE_MOWER_WORKER_TOKEN on Railway."})
            return report
        elif ws_pre.get("status") not in {"worker_api_disabled", "auth_mismatch"}:
            report.update({"ok": False, "paired": False, "env_written": False, "error": str(ws_pre.get("detail") or "control-plane /worker/status check failed"), "remediation": "Verify Cloud Gate /worker/status health before syncing CODE_MOWER_WORKER_TOKEN to Railway."})
            return report
        else:
            _write_worker_env_atomic(target_env, merged, home=base_home, expected_sig=initial_sig)
            env_written = True
            report["railway_hint"] = _build_railway_hint(railway_cmd, target_env=target_env, env_has_active_token=True, token_file=tok_path)
            rs = _sync_railway_worker_token(railway_cmd, token=token, run=runner, env=eff_env)
            rs["verified_host"] = dom_detail
            report["railway_sync"] = rs
            if not rs["ok"]:
                report.update({"ok": False, "paired": False, "env_written": True, "error": rs["error"], "remediation": f"Local worker.env was saved so the token is not lost if Railway partially applied it; inspect Railway or retry manually: {report['railway_hint']}"})
                return report
            cp = verify_control_plane_pairing(resolved_url, token=token, check_auth=True, allow_insecure_localhost=allow_insecure_localhost, timeout=valid_timeout, http_get=http_get)
            report["control_plane"] = cp
    if not cp["ok"]:
        ws, rz = (cp.get("worker_status") or {}), cp["readyz"]
        retry_tok = (["--token-file", str(tok_path)] if (not env_written and tok_path is not None) else (["--token-stdin"] if (not env_written and token_stdin) else []))
        retry_common = ["--control-plane-url", resolved_url, "--lanes", ",".join(valid_lanes), "--concurrency", str(valid_conc), *(["--env-file", str(target_env)] if env_file is not None else []), *(["--plist-path", str(target_plist)] if plist_path is not None else []), *(["--allow-insecure-localhost"] if allow_insecure_localhost else []), *(["--no-launchctl"] if no_launchctl else [])]
        pair_retry = ["code-mower", "worker", "pair", *retry_common, *retry_tok, *(["--skip-smoke"] if skip_smoke else []), "--apply"]
        if env_written and not pl_env_matches:
            inst_retry = ["code-mower", "worker", "service", "install", *retry_common, *(["--python", str(_expand(python_exe, home=base_home))] if python_exe is not None else [])]
            retry_text = f"`{shlex.join(inst_retry)} && {shlex.join(pair_retry)}`"
        else:
            retry_text = f"`{shlex.join(pair_retry)}`" + (" (re-supplying the same token on stdin)" if retry_tok == ["--token-stdin"] else "")
        if ws.get("status") == "auth_mismatch":
            err_msg = ws["detail"]
            if sync_railway:
                report["redeploy_pending"] = True
                rem_msg = f"Wait for the Cloud Gate Railway redeploy to finish and re-run {retry_text}, or verify `CODE_MOWER_WORKER_TOKEN` on Railway."
            else:
                report["railway_hint"] = None
                rem_msg = "Pass the existing Cloud Gate CODE_MOWER_WORKER_TOKEN via --token-file or --token-stdin, or re-run with --rotate-token --sync-railway --railway-service <svc> --railway-env <env> --apply to intentionally rotate the shared token across all workers."
        elif ws.get("status") == "worker_api_disabled":
            err_msg = ws["detail"]
            if sync_railway:
                report["redeploy_pending"] = True
                rem_msg = f"Wait for the Cloud Gate Railway redeploy to finish enabling /worker/status and re-run {retry_text}, or verify `CODE_MOWER_WORKER_TOKEN` and `CODE_MOWER_GATE_STATE_DB` on Railway."
            else:
                rem_msg = "Enable the worker API on Cloud Gate by setting CODE_MOWER_WORKER_TOKEN and CODE_MOWER_GATE_STATE_DB, then redeploy."
        elif not rz["ok"]:
            err_msg, rem_msg = rz["detail"], f"Check Cloud Gate deployment health (/readyz) and retry {retry_text}."
        else:
            err_msg, rem_msg = str(ws.get("detail") or "control-plane pairing handshake failed"), f"Verify Cloud Gate reachability and /worker/status health, then retry {retry_text}."
        report.update({"ok": False, "paired": False, "env_written": env_written, "error": err_msg, "remediation": rem_msg})
        return report
    if not env_written:
        _write_worker_env_atomic(target_env, merged, home=base_home, expected_sig=initial_sig)
        env_written = True
    report["env_written"], report["railway_hint"] = env_written, None
    report["service"] = (svc := run_worker_service_install(env_file=target_env, control_plane_url=resolved_url, lanes=valid_lanes, concurrency=valid_conc, plist_path=target_plist, python_exe=python_exe, no_launchctl=no_launchctl, allow_insecure_localhost=allow_insecure_localhost, run=runner, env=eff_env, home=base_home))
    if not skip_smoke:
        report["smoke"] = (sm := run_worker_smoke(lanes=valid_lanes, env_file=target_env, run=runner, env=eff_env, home=base_home))
        ok = bool(cp["ok"] and svc.get("ok") and sm.get("ok"))
    else:
        ok = bool(cp["ok"] and svc.get("ok"))
    report["ok"] = report["paired"] = ok
    return report
def _venv_incl_sys(venv_root: Path | None) -> bool:
    if venv_root is None:
        return False
    try:
        lines = (venv_root / "pyvenv.cfg").read_text(encoding="utf-8", errors="ignore").splitlines()
        return any(k.strip().lower() == "include-system-site-packages" and v.strip().lower() == "true" for ln in lines if "=" in ln for k, v in (ln.split("=", 1),))
    except OSError:
        return True
def _shares_local_install(py_path: str, *, env: Mapping[str, str], base_home: Path | None, pl_env: Mapping[str, Any] | None = None, run: RunFn = subprocess.run, probe_python: bool = False, check_runner_venv: bool = True) -> tuple[bool, str | None]:
    try:
        rv = runners.detect_local_runner_venv(env=env, home=base_home) if check_runner_venv else None
    except runners.RunnerError as exc:
        return True, f"unable to inspect local shared runner venv ({exc}); rerun with --skip-local"
    cli_p, w_p = Path(sys.executable), Path(os.path.abspath(py_path))
    cli_v = Path(os.path.realpath(str(cli_p.parent.parent))) if (cli_p.parent.parent / "pyvenv.cfg").is_file() else None
    w_v = Path(os.path.realpath(str(w_p.parent.parent))) if (w_p.parent.parent / "pyvenv.cfg").is_file() else None
    rv_v, us_dir = (Path(os.path.realpath(str(rv))) if rv is not None else None), self_update.site.getusersitepackages()
    cli_is_user = self_update._path_under(Path(__file__), us_dir)
    if (w_v is not None and rv_v is not None and w_v == rv_v) or (cli_v is not None and w_v is not None and cli_v == w_v) or ((cli_v is None or cli_is_user) and (w_v is None or _venv_incl_sys(w_v)) and os.path.realpath(sys.executable) == os.path.realpath(py_path)) or (probe_python and isinstance(pl_env, Mapping) and str(pl_env.get("PYTHONPATH") or "").strip()):
        return True, None
    if not probe_python or not (cli_v is None or cli_is_user) or (w_v is not None and not _venv_incl_sys(w_v)):
        return False, None
    try:
        sys_pl = self_update._non_venv_lock_key(sys.executable, is_user=False, run=run, env=env, strict=True)
        cli_tgts = {sys_pl, *([os.path.realpath(us_dir)] if (us_dir and (cli_is_user or (cli_v is None and self_update.site.ENABLE_USER_SITE and not os.access(sys_pl, os.W_OK)))) else ())}
    except self_update.SelfUpdateError:
        return True, None
    p_env = {**{k: v for k, v in env.items() if not k.upper().startswith("PYTHON")}, **({k: str(v) for k, v in pl_env.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(pl_env, Mapping) else {})}
    try:
        proc = run([py_path, "-P", "-c", "import os, site, sys; print('\\n'.join(os.path.realpath(p) for p in [*sys.path, *(site.getsitepackages() if hasattr(site, 'getsitepackages') else ()), *([site.getusersitepackages()] if site.ENABLE_USER_SITE else ())] if p))"], shell=False, capture_output=True, text=True, check=False, timeout=15.0, env=p_env)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return True, None
    return (True, None) if proc.returncode != 0 else (bool(cli_tgts & {os.path.realpath(ln.strip()) for ln in (proc.stdout or "").splitlines() if ln.strip()}), None)
def _looks_like_worker_invocation(argv: Any) -> bool:
    if not (isinstance(argv, list) and argv and all(isinstance(x, str) and x.strip() for x in argv)):
        return False
    return _is_worker_prog(argv) or "code_mower.worker" in argv or (any(Path(a).name == "code-mower" or a == "code_mower.cli" for a in argv) and "worker" in argv and "run" in argv) or any("code_mower.worker" in a or ("code-mower" in a and "worker" in a and "run" in a) for a in argv)
def _check_local_worker_conflict(env: Mapping[str, str], *, check_launchd: bool, run: RunFn, probe_python: bool = False, check_runner_venv: bool = True) -> str | None:
    conflict_msg = "local worker LaunchAgent shares this CLI or shared runner Python installation; rerun with --skip-local and upgrade the worker via --worker-hosts or `code-mower worker self-update --apply` while drained"
    try:
        base_home = runners._resolve_home(None, None if env is os.environ else env)
    except runners.RunnerError as exc:
        return f"unable to resolve home directory for local worker conflict check ({exc}); rerun with --skip-local"
    if base_home is not None and os.path.lexists(pl_dir := _plist_path(None, home=base_home).parent):
        if os.path.islink(pl_dir) or not os.path.isdir(pl_dir):
            return f"invalid LaunchAgents directory ({pl_dir}); rerun with --skip-local"
        try:
            cands = [c for c in sorted(pl_dir.iterdir()) if c.suffix == ".plist"]
        except OSError as exc:
            return f"unable to inspect LaunchAgents directory ({exc}); rerun with --skip-local"
        for cand in cands:
            if cand.is_symlink() and cand.name.startswith(LAUNCHAGENT_LABEL):
                return f"symlinked worker LaunchAgent plist ({cand}); rerun with --skip-local after inspecting local worker service"
            tp = Path(os.path.realpath(cand)) if cand.is_symlink() else cand
            if not tp.is_file():
                continue
            _, pl, pl_err = runners._load_plist_checked(tp)
            raw_p, pa = (pl.get("Program"), pl.get("ProgramArguments")) if pl is not None else (None, None)
            eff_p = [raw_p, *pa[1:]] if (isinstance(raw_p, str) and raw_p.strip() and isinstance(pa, list) and pa) else pa
            if ((pl_err or pl is None) and cand.name.startswith(LAUNCHAGENT_LABEL)) or (pl is not None and ((pl.get("Label") == LAUNCHAGENT_LABEL and (raw_p is not None or not _is_worker_prog(pa))) or (raw_p is not None and not _is_worker_prog(eff_p) and _is_worker_prog(pa)))):
                return f"{'unreadable' if (pl_err or pl is None) else 'invalid'} local worker LaunchAgent plist ({cand}); rerun with --skip-local after inspecting local worker service"
            if pl is not None and _looks_like_worker_invocation(eff_p):
                exe0 = str(eff_p[0])
                can_check = os.path.isabs(exe0) and (_PY_NAME_RE.fullmatch(Path(exe0).name) is not None or (Path(exe0).name == "code-mower" and (Path(exe0).parent.parent / "pyvenv.cfg").is_file()))
                if not can_check:
                    return f"custom local worker LaunchAgent plist ({cand}) uses an alternate invocation that cannot be verified as isolated; rerun with --skip-local after inspecting local worker service"
                shared, sh_err = _shares_local_install(exe0, env=env, base_home=base_home, pl_env=pl.get("EnvironmentVariables") if isinstance(pl.get("EnvironmentVariables"), Mapping) else None, run=run, probe_python=probe_python, check_runner_venv=check_runner_venv)
                if shared:
                    return sh_err or conflict_msg
    if check_launchd and sys.platform == "darwin":
        for dom in _launchd_domains():
            try:
                proc = run(["launchctl", "print", f"{dom}/{LAUNCHAGENT_LABEL}"], shell=False, capture_output=True, text=True, check=False, timeout=15.0)
            except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
                return f"unable to inspect launchd domain {dom} for local worker ({type(exc).__name__}); rerun with --skip-local"
            out, err = proc.stdout or "", proc.stderr or ""
            if proc.returncode == 0:
                m_a = _LAUNCHD_ARGS_RE.search(out)
                l_args = [ln.strip() for ln in m_a.group(1).splitlines() if ln.strip()] if m_a else []
                m_p = re.search(r"^\s*program\s*=\s*(\S.*)", out, re.MULTILINE)
                l_eff = [m_p.group(1).strip(), *l_args[1:]] if (m_p and l_args) else l_args
                if not _is_worker_prog(l_eff):
                    return f"loaded LaunchAgent {LAUNCHAGENT_LABEL} in {dom} has unverifiable arguments; rerun with --skip-local"
                shared, sh_err = _shares_local_install(str(l_eff[0]), env=env, base_home=base_home, pl_env={"PYTHONPATH": "1"} if re.search(r"\bPYTHONPATH\s*=>\s*\S", out) else None, run=run, probe_python=probe_python, check_runner_venv=check_runner_venv)
                if shared:
                    return sh_err or conflict_msg
            elif not (
                proc.returncode in {3, 112, 113, 125}
                or _NOT_LOADED_RE.search(f"{err}\n{out}")
                or _GUI_DOMAIN_UNAVAILABLE_RE.search(f"{err}\n{out}")
                or (dom.startswith("gui/") and _is_gui_domain_unavailable(proc, gui_domain=dom, run=run))
            ):
                return f"unable to inspect launchd domain {dom} for local worker ({err.strip() or f'exit {proc.returncode}'}); rerun with --skip-local"
    return None


def _read_drain_token(stream: TextIO | None = None) -> str:
    try:
        return _read_token_stdin(stream)
    except WorkerServiceError as exc:
        raise self_update.SelfUpdateError(str(exc)) from exc


def _verify_self_update_drain(control_plane_url: str | None, drain_token: str | None, run_owner: str | None, *, target_version: str | None = None, check_gate_version: bool = False, env: Mapping[str, str] | None = None, run: RunFn | None = None, check_local_worker: bool = False, check_runner_venv: bool = True, http_get: HttpGetFn | None = None) -> None:
    if check_local_worker:
        lw_err = _check_local_worker_conflict(os.environ if env is None else env, check_launchd=True, run=(subprocess.run if run is None else run), probe_python=True, check_runner_venv=check_runner_venv)
        if lw_err is not None:
            raise self_update.SelfUpdateError(lw_err)
    cg: str | None = None
    if control_plane_url:
        try:
            cg = worker._validate_control_plane_url(control_plane_url, allow_insecure_localhost=True)
        except (worker.WorkerError, ValueError) as exc:
            raise self_update.SelfUpdateError(str(exc)) from exc
    getter = _default_http_get if http_get is None else http_get
    if check_gate_version:
        if not cg:
            raise self_update.SelfUpdateError("--check-gate-version requires --control-plane-url")
        rc, raw, err = getter(f"{cg}/readyz", {"Accept": "application/json", "User-Agent": f"{self_update.PACKAGE_NAME}/{__version__}"}, self_update.DEFAULT_HTTP_TIMEOUT)
        rz = _parse_json_object(raw) if (err is None and rc == 200) else None
        try:
            ver_ok = rz is not None and isinstance(rv := rz.get("version"), str) and (
                target_version is None or self_update._parse_version(self_update.validate_version(rv.strip().lstrip("vV"))) == self_update._parse_version(target_version)
            )
        except ValueError:
            ver_ok = False
        if rz is None or rz.get("schema") != _CLOUD_GATE_HEALTH_SCHEMA or str(rz.get("status") or "").strip().lower() != "ok" or bool(rz.get("owner_action")) or (run_owner is not None and rz.get("worker_api_enabled") is False) or not ver_ok:
            raise self_update.SelfUpdateError(f"Cloud Gate /readyz unhealthy or version mismatch ({rz.get('version') if rz else 'unknown'} != {target_version or 'unknown'})")
    if run_owner is not None:
        if not isinstance(run_owner, str) or not run_owner.strip() or len(run_owner) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in run_owner):
            raise self_update.SelfUpdateError("invalid --require-drain-owner value")
        if not cg or not drain_token:
            raise self_update.SelfUpdateError("global drain ownership lost while waiting for local upgrade lock")
        sc, raw, err = getter(f"{cg}/worker/status", {"Accept": "application/json", "Authorization": f"Bearer {drain_token}", "User-Agent": f"{self_update.PACKAGE_NAME}/{__version__}"}, self_update.DEFAULT_HTTP_TIMEOUT)
        st = _parse_json_object(raw) if (err is None and sc == 200) else None
        ok_drain = (
            st is not None
            and st.get("schema") == _WORKER_STATUS_SCHEMA
            and st.get("draining") is True
            and st.get("global_draining") is True
            and isinstance(dws := st.get("draining_workers"), list)
            and len(dws) == 1
            and isinstance(dws[0], Mapping)
            and dws[0].get("worker_id") == "*"
            and dws[0].get("requested_by") == run_owner
            and type(st.get("in_flight_jobs")) is int
            and st["in_flight_jobs"] == 0
            and isinstance(ws := st.get("workers"), list)
            and all(isinstance(w, Mapping) and isinstance(w.get("stale"), bool) and (w["stale"] or (type(w.get("active_jobs")) is int and w["active_jobs"] == 0)) for w in ws)
        )
        if not ok_drain:
            raise self_update.SelfUpdateError("global drain ownership lost while waiting for local upgrade lock")


def run_worker_self_update(*, version: str | None = None, host: str | None = None, plist_path: str | Path | None = None, env_file: str | Path | None = None, apply: bool = False, no_downgrade: bool = False, verify_release: bool = False, require_drain_owner: str | None = None, control_plane_url: str | None = None, check_gate_version: bool = False, no_launchctl: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, self_update_fn: Callable[..., dict[str, Any]] | None = None, http_get: HttpGetFn | None = None, _lock_stack: ExitStack | None = None) -> dict[str, Any]:
    if _lock_stack is None:
        with ExitStack() as ls: return run_worker_self_update(version=version, host=host, plist_path=plist_path, env_file=env_file, apply=apply, no_downgrade=no_downgrade, verify_release=verify_release, require_drain_owner=require_drain_owner, control_plane_url=control_plane_url, check_gate_version=check_gate_version, no_launchctl=no_launchctl, run=run, env=env, home=home, self_update_fn=self_update_fn, http_get=http_get, _lock_stack=ls)  # noqa: E701
    if version is not None:
        try: version = self_update.validate_version(version)  # noqa: E701
        except ValueError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    if require_drain_owner is not None: _req(isinstance(require_drain_owner, str) and bool(require_drain_owner.strip()) and len(require_drain_owner) <= 128 and not any(ord(c) < 32 or ord(c) == 127 for c in require_drain_owner), "invalid --require-drain-owner value")  # noqa: E701
    if control_plane_url is not None:
        try: worker._validate_control_plane_url(control_plane_url, allow_insecure_localhost=True)  # noqa: E701
        except (worker.WorkerError, ValueError) as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    runner = subprocess.run if run is None else run
    if host is not None: return _run_remote(host, ["code-mower", "worker", "self-update", "--json", *(["--apply"] if apply else []), *(["--no-downgrade"] if no_downgrade else []), *(["--verify-release"] if verify_release else []), *(["--check-gate-version"] if check_gate_version else []), *(["--no-launchctl"] if no_launchctl else [])], run=runner, extras={"--version": version, "--plist-path": plist_path, "--env-file": env_file, "--require-drain-owner": require_drain_owner, "--control-plane-url": control_plane_url}, timeout=runners.REMOTE_UPGRADE_SSH_TIMEOUT, expected_action="self-update")  # noqa: E701
    base_home = _home(home, env)
    tp, mutated, pl_prog = _plist_path(plist_path, home=base_home), False, []
    def _check_drain(cur_prog: Sequence[Any], *, check_target_ver: str | None = None, forbid_downgrade: bool | None = None, live_target_ver: str | None = None) -> None:
        pl_env = _env_path(_plist_flag(cur_prog, "--env-file"), home=base_home); _req(env_file is None or os.path.realpath(_env_path(env_file, home=base_home)) == os.path.realpath(pl_env), "worker --env-file does not match LaunchAgent plist --env-file"); w_env, allow_loc = _load_env(pl_env), ("--allow-insecure-localhost" in cur_prog)  # noqa: E702
        pl_ev_map = raw_ev if isinstance(raw_ev := pl_dict.get("EnvironmentVariables"), Mapping) else {}
        try: cp_u = worker._validate_control_plane_url(str(_plist_flag(cur_prog, "--control-plane-url") or w_env.get(worker.CONTROL_PLANE_URL_ENV_KEY) or pl_ev_map.get(worker.CONTROL_PLANE_URL_ENV_KEY) or ""), allow_insecure_localhost=allow_loc); chk_u = [worker._validate_control_plane_url(raw.strip(), allow_insecure_localhost=allow_loc) for raw in (w_env.get(worker.CONTROL_PLANE_URL_ENV_KEY), w_env.get(CLOUD_GATE_URL_ENV_KEY), pl_ev_map.get(worker.CONTROL_PLANE_URL_ENV_KEY), control_plane_url) if isinstance(raw, str) and raw.strip()]  # noqa: E701, E702
        except (worker.WorkerError, ValueError) as exc: raise WorkerServiceError(f"unable to revalidate drain ownership: {exc}") from exc  # noqa: E701
        _req(all(u == cp_u for u in chk_u), "worker control-plane URL conflicts with worker.env or requested gate before sending credentials")
        h_pref, eff_wid, svc_running, svc_stopped = (re.sub(r"[^A-Za-z0-9._-]+", "-", socket.gethostname()).strip(".-") or "worker")[:96], _plist_flag(cur_prog, "--worker-id"), False, False
        if sys.platform == "darwin" and not no_launchctl:
            svc_st = run_worker_service_status(env_file=pl_env, plist_path=tp, no_launchctl=False, run=runner, env=env, home=base_home); svc_running, svc_stopped = (svc_st.get("running") is not False), (svc_st.get("running") is False)  # noqa: E702
            _req((svc_st.get("healthy") is True if svc_running else not any(isinstance(i, str) and ("launchctl print failed" in i or "multiple launchd domains" in i) for i in (svc_st.get("issues") or ()))), f"loaded LaunchAgent unhealthy or ambiguous before worker upgrade: {'; '.join(svc_st.get('issues') or ())}")
            if svc_st.get("loaded") is True:
                dom = svc_st.get("launchd_domain")
                lp = _run_cmd(["launchctl", "print", f"{dom}/{LAUNCHAGENT_LABEL}"], run=runner) if isinstance(dom, str) else None
                lp_out = lp.stdout or "" if (lp is not None and lp.returncode == 0) else ""
                ma, mp_exe, mp_pid, m_de, m_ie, me = (_LAUNCHD_ARGS_RE.search(lp_out), re.search(r"^\s*program\s*=\s*(\S.*)", lp_out, re.MULTILINE), _PID_RE.search(lp_out), re.search(r"^\s*default\s+environment\s*=\s*\{([^}]*)\}", lp_out, re.MULTILINE | re.S), re.search(r"^\s*inherited\s+environment\s*=\s*\{([^}]*)\}", lp_out, re.MULTILINE | re.S), re.search(r"^\s*environment\s*=\s*\{([^}]*)\}", lp_out, re.MULTILINE | re.S))
                pl_ev = {k: str(v) for k, v in pl_ev_map.items() if isinstance(k, str) and isinstance(v, str)}
                ld_ev = {m.group(1).strip(): m.group(2).strip() for blk in (m_de, m_ie, me) if blk is not None for ln in blk.group(1).splitlines() if (m := re.match(r"^\s*([^=\s]+)\s*=>\s*(.*)$", ln))}
                env_ok = (not pl_ev or me is not None) and all(ld_ev.get(k) == pl_ev.get(k) for k in ({*pl_ev} | {k for k in ld_ev if k.upper().startswith(("PYTHON", "CODE_MOWER_"))}))
                _req(lp is not None and lp.returncode == 0 and ma is not None and [ln.strip() for ln in ma.group(1).splitlines() if ln.strip()] == [str(x) for x in cur_prog] and (mp_exe is None or mp_exe.group(1).strip() == str(cur_prog[0])) and env_ok and (not svc_running or (mp_pid is not None and int(mp_pid.group(1)) == svc_st.get("pid") and isinstance(svc_st.get("worker_id"), str) and bool(svc_st["worker_id"]))), f"loaded LaunchAgent {LAUNCHAGENT_LABEL} arguments, environment, or identity drifted from plist {tp}")
            eff_wid = eff_wid or svc_st.get("worker_id")
        if check_gate_version:
            rc, rraw, rerr = (http_get or _default_http_get)(f"{cp_u}/readyz", {"Accept": "application/json", "User-Agent": f"code-mower-worker/{__version__}"}, worker.DEFAULT_HTTP_TIMEOUT_SECONDS); rz = _parse_json_object(rraw) if (rerr is None and rc == 200) else None  # noqa: E702
            try: rz_ver_ok = check_target_ver is not None and rz is not None and isinstance(rv := rz.get("version"), str) and self_update._parse_version(self_update.validate_version(rv.strip().lstrip("vV"))) == self_update._parse_version(check_target_ver)  # noqa: E701
            except ValueError: rz_ver_ok = False  # noqa: E701
            _req(rz is not None and rz.get("schema") == _CLOUD_GATE_HEALTH_SCHEMA and str(rz.get("status") or "").strip().lower() == "ok" and not bool(rz.get("owner_action")) and rz.get("worker_api_enabled") is not False and rz_ver_ok, f"Cloud Gate /readyz unhealthy or version mismatch ({rz.get('version') if rz else 'unknown'} != {check_target_ver or 'unknown'}) under worker lock")
        if require_drain_owner is not None:
            sc, sraw, serr = (http_get or _default_http_get)(f"{cp_u}/worker/status", {"Accept": "application/json", "Authorization": f"Bearer {w_env[worker.WORKER_TOKEN_ENV_KEY]}", "User-Agent": f"code-mower-worker/{__version__}"}, worker.DEFAULT_HTTP_TIMEOUT_SECONDS); st = _parse_json_object(sraw) if (serr is None and sc == 200) else None  # noqa: E702
            _req(st is not None and st.get("schema") == _WORKER_STATUS_SCHEMA and st.get("draining") is True and st.get("global_draining") is True and isinstance(dws := st.get("draining_workers"), list) and len(dws) == 1 and isinstance(dws[0], Mapping) and dws[0].get("worker_id") == "*" and dws[0].get("requested_by") == require_drain_owner and type(st.get("in_flight_jobs")) is int and st["in_flight_jobs"] == 0 and isinstance(ws := st.get("workers"), list) and all(isinstance(w, Mapping) and isinstance(w.get("stale"), bool) and ((w["stale"] and (svc_stopped or (w.get("worker_id") != eff_wid if eff_wid is not None else not (isinstance(w.get("worker_id"), str) and w["worker_id"].startswith(f"{h_pref}-"))))) or (type(w.get("active_jobs")) is int and w["active_jobs"] == 0)) for w in ws), "global drain ownership lost or jobs in flight after acquiring worker upgrade lock")
            _req((not svc_running) or (isinstance(eff_wid, str) and any(w.get("worker_id") == eff_wid and w.get("stale") is False for w in ws)), f"running worker {eff_wid or 'unknown'} is not online on control plane {cp_u}")
            _req((not svc_stopped) or (not isinstance(eff_wid, str)) or (not any(w.get("worker_id") == eff_wid and w.get("stale") is False for w in ws)), f"stopped worker {eff_wid} collides with an active worker on control plane {cp_u}")
            if (no_downgrade if forbid_downgrade is None else forbid_downgrade) and (lv_tgt := live_target_ver or check_target_ver) is not None:
                for lw in (w for w in ws if not w["stale"] and (w.get("worker_id") == eff_wid if eff_wid is not None else (isinstance(w.get("worker_id"), str) and w["worker_id"].startswith(f"{h_pref}-")))):
                    try: lv_ok = isinstance(raw_lv := lw.get("version"), str) and self_update._parse_version(self_update.validate_version(raw_lv.strip().lstrip("vV"))) <= self_update._parse_version(lv_tgt)  # noqa: E701
                    except ValueError: lv_ok = False  # noqa: E701
                    _req(lv_ok, f"refusing worker downgrade: live worker {lw.get('worker_id')} reports version {lw.get('version') or 'unknown'} vs target {lv_tgt}")
    if self_update_fn is None or (apply and (require_drain_owner is not None or check_gate_version)):
        pl_dict = _load_owned_plist(tp, "update"); pl_prog = pl_dict["ProgramArguments"] if (pl_dict.get("Program") is None and _is_worker_prog(pl_dict.get("ProgramArguments"))) else []; _req(bool(pl_prog), f"LaunchAgent plist invalid or missing worker ProgramArguments: {tp}")  # noqa: E702
    chk_ver = version
    if self_update_fn is not None:
        if apply and (require_drain_owner is not None or check_gate_version): _check_drain(pl_prog, check_target_ver=chk_ver)  # noqa: E701
        try: upd = self_update_fn(version=version, dry_run=not apply, skip_runner_venv=True, run=runner, env=env, home=home, **({"no_downgrade": True} if no_downgrade else {}))  # noqa: E701
        except (self_update.SelfUpdateError, ValueError) as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
        mutated = bool(apply and (upd.get("status") == "updated" or not upd.get("ok")))
    else:
        d_py = Path(os.path.abspath(pl_prog[0])); d_v, d_real = (Path(os.path.realpath(str(d_py.parent.parent))) if (d_py.parent.parent / "pyvenv.cfg").is_file() else None), os.path.realpath(str(d_py))  # noqa: E702
        try: chk_ver = target_ver = self_update.fetch_pypi_version(version) if (version is None or verify_release) else version  # noqa: E701
        except (self_update.SelfUpdateError, ValueError) as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
        inst_env = {**{k: v for k, v in (os.environ if env is None else env).items() if not k.upper().startswith(("PIP_", "PYTHON", "UV_")) and k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}, "PIP_CONFIG_FILE": os.devnull, "PIP_USER": "0", "PYTHONNOUSERSITE": "1", "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1"}
        try:
            d_lk = self_update._non_venv_lock_key(d_py, run=runner, env=inst_env, strict=apply) if d_v is None else ""; (apply and _lock_stack.enter_context(runners._venv_upgrade_lock(d_v, timeout_seconds=self_update.INSTALLER_TIMEOUT) if d_v is not None else self_update._non_venv_lock_cm(d_lk, lk_home=base_home, timeout_seconds=self_update.INSTALLER_TIMEOUT)))  # noqa: E702
            if apply:
                pl_dict = _load_owned_plist(tp, "update"); pl_prog = pl_dict["ProgramArguments"] if (pl_dict.get("Program") is None and _is_worker_prog(pl_dict.get("ProgramArguments"))) else []; n_py = Path(os.path.abspath(pl_prog[0])) if pl_prog else None  # noqa: E702
                n_v = Path(os.path.realpath(str(n_py.parent.parent))) if (n_py is not None and (n_py.parent.parent / "pyvenv.cfg").is_file()) else None; _req(n_py is not None and os.path.realpath(str(n_py)) == d_real and ((d_v == n_v) if (d_v is not None or n_v is not None) else (self_update._non_venv_lock_key(n_py, run=runner, env=inst_env, strict=True) == d_lk)), f"LaunchAgent plist changed while waiting for worker upgrade lock: {tp}"); d_py = n_py  # noqa: E702
        except (self_update.SelfUpdateError, file_locks.FileLockError, OSError) as exc: raise WorkerServiceError(f"unable to lock worker venv for self-update: {exc}") from exc  # noqa: E701
        eff_probe_env = {**{k: v for k, v in (os.environ if env is None else env).items() if not k.upper().startswith("PYTHON")}, **({k: str(v) for k, v in pl_ev.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(pl_ev := pl_dict.get("EnvironmentVariables"), Mapping) else {})}
        def _probe_ver(pe: Mapping[str, str], *, check_dist: bool = False) -> tuple[str | None, bool]:
            try: pv = _run_cmd([str(d_py), "-P", "-m", "code_mower.cli", "--version"], run=runner, timeout=runners.VERIFY_TIMEOUT, env=pe)  # noqa: E701
            except WorkerServiceError: return None, False  # noqa: E701
            if pv.returncode == 0 and (m := runners.VERSION_TOKEN_RE.search(pv.stdout or "")):
                try: return runners.validate_version(m.group(1)), True  # noqa: E701
                except ValueError: return None, False  # noqa: E701
            has_dist = runners._venv_has_dist_info(d_v, d_py) if d_v is not None else (os.path.isdir(d_lk) and any(Path(d_lk).glob("code_mower-*.dist-info")))
            return (None, False) if pv.returncode == 0 else (None, bool(re.search(r"No module named ['\"]code_mower['\"]", f"{pv.stderr or ''}\n{pv.stdout or ''}") and (not check_dist or not has_dist)))
        def _probe_path(pe: Mapping[str, str]) -> tuple[str | None, bool]:
            try: pp = _run_cmd([str(d_py), "-P", "-c", "import code_mower, os; print(os.path.realpath(code_mower.__file__ or ''))"], run=runner, timeout=runners.VERIFY_TIMEOUT, env=pe); return (pp.stdout.strip(), True) if pp.returncode == 0 else (None, False)  # noqa: E701, E702
            except WorkerServiceError: return None, False  # noqa: E701
        (before_ver, before_ok), (eff_ver, eff_ok) = _probe_ver(inst_env, check_dist=True), _probe_ver(eff_probe_env)
        already_ok = before_ok and eff_ok and eff_ver is not None and ((self_update._parse_version(eff_ver) >= self_update._parse_version(target_ver) and (before_ver is None or self_update._parse_version(before_ver) >= self_update._parse_version(target_ver))) if version is None else (no_downgrade and self_update._parse_version(eff_ver) == self_update._parse_version(target_ver) and (before_ver is None or self_update._parse_version(before_ver) == self_update._parse_version(target_ver)))); forbid_dg = (version is not None and no_downgrade) or (version is None and not already_ok)  # noqa: E702
        if forbid_dg: _req(before_ok and eff_ok and (eff_ver is not None or not no_downgrade) and all(self_update._parse_version(v) <= self_update._parse_version(target_ver) for v in (before_ver, eff_ver) if v is not None), f"refusing worker downgrade from {max((v for v in (before_ver, eff_ver) if v is not None), key=self_update._parse_version, default='unknown')} to {target_ver}; omit --no-downgrade to downgrade explicitly")  # noqa: E701
        if not already_ok:
            if eff_ok and eff_ver is not None:
                _req(before_ok and before_ver == eff_ver and ((ip := _probe_path(inst_env))[1] and (ep := _probe_path(eff_probe_env))[1] and ip[0] == ep[0] and (runner is not subprocess.run or bool(ip[0]))), f"worker effective environment ({eff_ver}) shadows isolated target ({before_ver or 'missing'}); upgrade the active installation or use a dedicated worker venv")
            elif before_ok and before_ver is not None and not eff_ok:
                _req(False, "worker effective environment failed probe while isolated target is installed; inspect LaunchAgent PYTHONPATH/user-site before updating")
        repair = not (before_ok and eff_ok)
        inst_argv = None if already_ok else ([str(d_py), "-P", "-m", "pip", "install", "--upgrade", "--no-cache-dir", *(["--force-reinstall"] if repair else ()), f"{self_update.PACKAGE_NAME}=={target_ver}"] if _run_cmd([str(d_py), "-P", "-m", "pip", "--version"], run=runner, timeout=15.0, env=inst_env).returncode == 0 else ([uv_bin, "pip", "install", "--python", str(d_py), "--no-cache", "--upgrade", *(["--reinstall"] if repair else ()), f"{self_update.PACKAGE_NAME}=={target_ver}"] if (uv_bin := shutil.which("uv", path=inst_env.get("PATH"))) else _req(False, f"pip and uv unavailable for worker interpreter {d_py}")))
        live_after = (eff_ver or before_ver) if already_ok else target_ver
        if apply and (require_drain_owner is not None or check_gate_version): _check_drain(pl_prog, check_target_ver=live_after, forbid_downgrade=(no_downgrade or version is None), live_target_ver=live_after)  # noqa: E701
        if apply and not already_ok and inst_argv is not None: _req(_load_owned_plist(tp, "update") == pl_dict, f"LaunchAgent plist changed before worker upgrade: {tp}")  # noqa: E701
        try: proc = None if (not apply or already_ok or inst_argv is None) else _run_cmd(inst_argv, run=runner, timeout=self_update.INSTALLER_TIMEOUT, env=inst_env)  # noqa: E701
        except WorkerServiceError as exc: return {"schema_version": SCHEMA_VERSION, "action": "self-update", "host": "local", "dry_run": False, "ok": False, "status": "post_install_failed", "mutated": True, "before_version": before_ver or eff_ver or __version__, "after_version": target_ver, "error": str(exc), "restart": None, "service": None}  # noqa: E701
        mutated = proc is not None
        upd = {"ok": True if proc is None else proc.returncode == 0, "status": ("up_to_date" if already_ok else "dry_run") if proc is None else (("updated" if before_ver != target_ver else "up_to_date") if proc.returncode == 0 else "error"), "current_version": before_ver or eff_ver or "unknown", "new_version": (eff_ver or before_ver) if already_ok else target_ver, "command": inst_argv, "daemon_python": str(d_py), **({"error": f"worker upgrade failed (exit {proc.returncode})"} if (proc is not None and proc.returncode != 0) else {})}
    base = {"schema_version": SCHEMA_VERSION, "action": "self-update", "host": "local", "dry_run": not apply, "before_version": str(upd.get("current_version") or __version__), "after_version": str(upd.get("new_version") or upd.get("target_version") or __version__), "update": upd}
    if not apply or not upd.get("ok"): return {**base, "ok": bool(upd.get("ok", True)) if not apply else False, "status": "dry_run" if not apply else "error", **({"mutated": True} if (apply and mutated) else {}), **({"error": str(upd.get("error") or "self-update failed")} if apply else {}), "restart": None, "service": None}  # noqa: E701
    try:
        if self_update_fn is None: post_eff = _probe_ver(eff_probe_env)[0]; _req(post_eff is not None and self_update._parse_version(post_eff) == self_update._parse_version(base["after_version"]), f"effective worker daemon version ({post_eff or 'unknown'}) != expected {base['after_version']} before restart")  # noqa: E701, E702
        if require_drain_owner is not None or check_gate_version: post_pl = _load_owned_plist(tp, "update"); _req(post_pl == pl_dict, f"LaunchAgent plist changed before worker restart: {tp}"); _check_drain(pl_prog, check_target_ver=(live_after if self_update_fn is None else chk_ver), forbid_downgrade=((no_downgrade or version is None) if self_update_fn is None else None), live_target_ver=(live_after if self_update_fn is None else None))  # noqa: E701, E702
        mutated = True
        restart, svc = run_worker_service_restart(plist_path=plist_path, no_launchctl=no_launchctl, run=runner, env=env, home=home), run_worker_service_status(env_file=env_file, plist_path=plist_path, no_launchctl=no_launchctl, run=runner, env=env, home=home)
    except WorkerServiceError as exc: return {**base, "ok": False, "status": "post_install_failed", "mutated": mutated, "error": str(exc), "restart": None, "service": None}  # noqa: E701
    ver_mismatch = self_update_fn is None and (not isinstance(svc_ver := svc.get("version"), str) or self_update._parse_version(svc_ver) != self_update._parse_version(base["after_version"]))
    ok = bool(upd.get("ok") and restart.get("ok") and svc.get("healthy") and not ver_mismatch)
    err = f"worker daemon version ({svc.get('version') or 'unknown'}) != expected {base['after_version']}" if ver_mismatch else ("; ".join(svc.get("issues") or ()) or "worker service unhealthy after restart" if not svc.get("healthy") else None)
    return {**base, "ok": ok, "status": str(upd.get("status") or "updated") if ok else ("verification_failed" if ver_mismatch else "unhealthy"), **({"mutated": True} if (mutated and not ok) else {}), **({"error": err} if err else {}), "restart": restart, "service": svc}
def render_worker_text(report: Mapping[str, Any]) -> str:
    action, lines = str(report.get("action") or "worker"), [f"code-mower worker {report.get('action') or 'worker'} ({report.get('host') or 'local'})"]
    if report.get("error"):
        lines.append(f"error: {report['error']}")
        if report.get("remediation"): lines.append(f"remediation: {report['remediation']}")  # noqa: E701
        return "\n".join(lines) + "\n"
    if action == "init": lines.extend([f"Mode: {'dry-run (pass --apply to write files)' if report.get('dry_run') else 'applied'}", f"Env file: {report.get('env_file')} (0600, token {report.get('token_action')})", f"Plist: {report.get('plist_path')}", f"Lanes: {', '.join(report.get('lanes') or ())}  Concurrency: {report.get('concurrency')}", f"Control plane: {report.get('control_plane_url') or 'unset'}", f"Railway sync: {report.get('railway_hint')}"])  # noqa: E701
    elif action == "pair":
        cp = report.get("control_plane") if isinstance(report.get("control_plane"), Mapping) else {}
        rz = cp.get("readyz") if isinstance(cp.get("readyz"), Mapping) else {}
        ws = cp.get("worker_status") if isinstance(cp.get("worker_status"), Mapping) else {}
        sm = report.get("smoke") if isinstance(report.get("smoke"), Mapping) else None
        lines.extend([f"Mode: {'dry-run (pass --apply to pair)' if report.get('dry_run') else 'applied'}  Paired: {report.get('paired')}", f"Control plane: {report.get('control_plane_url') or 'unset'} (readyz={rz.get('status', 'skipped')}, auth={ws.get('status', 'skipped')})", f"Env file: {report.get('env_file')} (0600, token {report.get('token_action')})", f"Plist: {report.get('plist_path')}  Lanes: {', '.join(report.get('lanes') or ())}  Concurrency: {report.get('concurrency')}", *([f"Railway sync: {report['railway_hint']}"] if report.get("railway_hint") else []), *([f"Smoke: {sm.get('status')}", *(f"- {c.get('provider')}: {c.get('status')} - {c.get('detail')}" for c in (sm.get("checks") or ()) if isinstance(c, Mapping) and not c.get("ok"))] if sm and not sm.get("ok") else [])])
    elif action == "service.status": lines.extend([f"Healthy: {report.get('healthy')}  Version: {report.get('version') or 'unknown'}", f"Plist: {report.get('plist_path')} (exists={report.get('plist_exists')}, ok={report.get('plist_ok')})", f"Env: {report.get('env_file')} (ok={report.get('env_ok')}, token_present={report.get('token_present')})", *(["Control plane: " + ("ok" if report.get("control_plane_ok") else f"failed ({report.get('control_plane_error') or 'unknown'})")] if report.get("control_plane_checked") else []), *(f"warning: {i}" for i in (report.get("issues") or ()))])  # noqa: E701
    elif action == "smoke":
        sm = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
        lines.extend([f"Status: {report.get('status')} ({sm.get('passed', 0)}/{sm.get('total', 0)} passed)", *(f"- {c.get('provider')}: {c.get('status')} - {c.get('detail')}" for c in (report.get("checks") or ()) if isinstance(c, Mapping))])
    else: lines.append(f"Status: {report.get('status', 'ok' if report.get('ok') else 'failed')}")  # noqa: E701
    return "\n".join(lines) + "\n"
def _emit(report: Mapping[str, Any], *, as_json: bool) -> int:
    ok = bool(report.get("ok"))
    print(json.dumps(report, indent=2, sort_keys=True) if as_json else render_worker_text(report), end="\n" if as_json else "", file=sys.stdout if (as_json or ok) else sys.stderr)
    return 0 if ok else 1
def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["run"]: return worker.run_worker_main(raw[1:])  # noqa: E701
    sub = (parser := argparse.ArgumentParser(prog="code-mower worker", description="Manage the single-process Code Mower audit worker daemon.")).add_subparsers(dest="command", required=True)
    sub.add_parser("run", add_help=False, help="Run the worker daemon in the foreground.")
    ep, lc = (("--env-file", {"type": Path, "default": None}), ("--plist-path", {"type": Path, "default": None}), ("--no-launchctl", {"action": "store_true"}), ("--json", {"action": "store_true"})), (("--lanes", {"default": ",".join(DEFAULT_LANES)}), ("--concurrency", {"type": int, "default": worker.DEFAULT_CONCURRENCY}))
    for name, hlp, specs in (("init", "Initialize 0600 worker.env, install LaunchAgent, and run smoke probes.", (("--control-plane-url", {"default": None}), *lc, *ep, ("--import-env", {"type": Path, "default": None}), ("--rotate-token", {"action": "store_true"}), ("--apply", {"action": "store_true"}), ("--skip-smoke", {"action": "store_true"}), ("--allow-insecure-localhost", {"action": "store_true"}))), ("pair", "Pair a worker host with a Cloud Gate control plane, verify /worker/status, install LaunchAgent, and run smoke probes.", (("--control-plane-url", {"default": None}), *lc, *ep, ("--railway-service", {"default": None}), ("--railway-env", {"default": None}), ("--sync-railway", {"action": "store_true"}), ("--apply", {"action": "store_true"}), ("--skip-smoke", {"action": "store_true"}), ("--allow-insecure-localhost", {"action": "store_true"}))), ("smoke", "Run isolated provider smoke probes for worker lanes.", (("--lanes", {"default": None}), ("--env-file", {"type": Path, "default": None}), ("--host", {"default": None}), ("--timeout", {"type": float, "default": runners.DEFAULT_SMOKE_TIMEOUT}), ("--json", {"action": "store_true"}))), ("self-update", "Upgrade code-mower and restart the worker LaunchAgent.", (("--version", {"default": None}), ("--host", {"default": None}), *ep, ("--apply", {"action": "store_true"}), ("--no-downgrade", {"action": "store_true"}), ("--verify-release", {"action": "store_true"}), ("--require-drain-owner", {"default": None}), ("--control-plane-url", {"default": None}), ("--check-gate-version", {"action": "store_true"})))):
        p = sub.add_parser(name, help=hlp)
        for fl, kw in specs: p.add_argument(fl, **kw)  # noqa: E701
        if name == "pair":
            tok_grp = p.add_mutually_exclusive_group()
            tok_grp.add_argument("--token-stdin", action="store_true")
            tok_grp.add_argument("--token-file", type=Path, default=None)
            tok_grp.add_argument("--rotate-token", action="store_true")
    svc_sub = sub.add_parser("service", help="Install, inspect, restart, or remove the worker LaunchAgent.").add_subparsers(dest="service_cmd", required=True)
    for name, specs in (("install", (("--control-plane-url", {"default": None}), *lc, *ep, ("--python", {"dest": "python_exe", "type": Path, "default": None}), ("--allow-insecure-localhost", {"action": "store_true"}))), ("status", (("--host", {"default": None}), ("--check-control-plane", {"action": "store_true"}), ("--control-plane-url", {"default": None}), *ep)), ("restart", (("--plist-path", {"type": Path, "default": None}), ("--host", {"default": None}), ("--no-launchctl", {"action": "store_true"}), ("--json", {"action": "store_true"}))), ("remove", (("--remove-env", {"action": "store_true"}), ("--host", {"default": None}), *ep))):
        p = svc_sub.add_parser(name)
        for fl, kw in specs: p.add_argument(fl, **kw)  # noqa: E701
    args = parser.parse_args(raw)
    action = f"service.{args.service_cmd}" if args.command == "service" else args.command
    dispatch: dict[str, Callable[..., dict[str, Any]]] = {"init": run_worker_init, "pair": run_worker_pair, "smoke": run_worker_smoke, "self-update": run_worker_self_update, "service.install": run_worker_service_install, "service.status": run_worker_service_status, "service.restart": run_worker_service_restart, "service.remove": run_worker_service_remove}
    try: rep = dispatch[action](**{k: v for k, v in vars(args).items() if k not in {"command", "service_cmd", "json"}})  # noqa: E701
    except WorkerServiceError as exc: return _emit({"schema_version": SCHEMA_VERSION, "action": action, "ok": False, "error": str(exc)}, as_json=bool(getattr(args, "json", False)))  # noqa: E701
    return _emit(rep, as_json=bool(getattr(args, "json", False)))
if __name__ == "__main__": raise SystemExit(main())  # noqa: E701
