"""Lifecycle CLI, LaunchAgent management, smoke probes, and self-update for `code-mower worker`."""
from __future__ import annotations

import argparse, json, os, plistlib, re, secrets, shlex, shutil, stat, subprocess, sys, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import __version__, runners, self_update, worker

SCHEMA_VERSION, LAUNCHAGENT_LABEL, DEFAULT_PLIST_REL, DEFAULT_LOG_DIR_REL = "code_mower.worker_service.v1", "com.codemower.worker", Path("Library/LaunchAgents/com.codemower.worker.plist"), Path(".local/state/code-mower")
DEFAULT_LANES, CLOUD_GATE_URL_ENV_KEY, DEFAULT_AGY_COMMAND = worker.DEFAULT_LANES, "CODE_MOWER_CLOUD_GATE_URL", "agy"
SAFE_IMPORT_ENV_KEYS: frozenset[str] = frozenset().union(*worker._LANE_PROVIDER_ENV_KEYS.values()) | frozenset({"PATH", "GH_TOKEN"})
_DEFAULT_LAUNCHD_PATH, _PID_RE, _RUN_STATE_RE, _NOT_LOADED_RE, _PY_NAME_RE = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", re.compile(r"\bpid\s*=\s*(\d+)\b"), re.compile(r"\bstate\s*=\s*running\b"), re.compile(r"(?:could not find|not found|no such process|not loaded)", re.IGNORECASE), re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", re.IGNORECASE)
_REQUIRED_SESSION_TYPES = ("Aqua", "Background")
_GUI_DOMAIN_UNAVAILABLE_RE = re.compile(r"(?:could not find domain|domain does not support specified action|bootstrap failed:\s*(?:112|113|125)\b)", re.IGNORECASE)
_GUI_IO_ERROR_RE = re.compile(r"(?:input/output error|bootstrap failed:\s*5\b|boot-out failed:\s*5\b)", re.IGNORECASE)
RunFn = Callable[..., subprocess.CompletedProcess[str]]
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
def run_worker_service_status(*, env_file: str | Path | None = None, plist_path: str | Path | None = None, host: str | None = None, no_launchctl: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    runner = subprocess.run if run is None else run
    if host is not None: return _run_remote(host, ["code-mower", "worker", "service", "status", "--json", *(["--no-launchctl"] if no_launchctl else [])], run=runner, extras={"--env-file": env_file, "--plist-path": plist_path}, expected_action="service.status")  # noqa: E701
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
    if plist_exists and prog:
        eff_url = plist_url or parsed_env.get(worker.CONTROL_PLANE_URL_ENV_KEY) or parsed_env.get(CLOUD_GATE_URL_ENV_KEY)
        try: safe_url = worker._validate_control_plane_url(str(eff_url or ""), allow_insecure_localhost=("--allow-insecure-localhost" in prog))  # noqa: E701
        except worker.WorkerError as exc: issues.append(f"LaunchAgent control-plane URL invalid: {exc}")  # noqa: E701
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
    return {"schema_version": SCHEMA_VERSION, "action": "service.status", "ok": True, "healthy": not issues, "host": "local", "label": LAUNCHAGENT_LABEL, "version": daemon_ver, "cli_version": __version__, "daemon_python": daemon_py, "plist_path": str(target_plist), "plist_exists": plist_exists, "plist_ok": plist_ok, "session_create": session_create, "lanes": plist_lanes, "concurrency": plist_conc, "control_plane_url": safe_url, "env_file": str(target_env), "env_exists": env_exists, "env_ok": env_ok, "token_present": token_present, "env_keys": env_keys, "launchctl_checked": launchctl_checked, "loaded": loaded, "running": running, "pid": pid, "launchd_domain": launchd_domain, "issues": issues}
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
def run_worker_self_update(*, version: str | None = None, host: str | None = None, plist_path: str | Path | None = None, env_file: str | Path | None = None, apply: bool = False, no_launchctl: bool = False, run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, self_update_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    if version is not None:
        try: version = self_update.validate_version(version)  # noqa: E701
        except ValueError as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    runner = subprocess.run if run is None else run
    if host is not None: return _run_remote(host, ["code-mower", "worker", "self-update", "--json", *(["--apply"] if apply else []), *(["--no-launchctl"] if no_launchctl else [])], run=runner, extras={"--version": version, "--plist-path": plist_path, "--env-file": env_file}, timeout=runners.REMOTE_UPGRADE_SSH_TIMEOUT, expected_action="self-update")  # noqa: E701
    base_home = _home(home, env)
    if self_update_fn is not None:
        try: upd = self_update_fn(version=version, dry_run=not apply, skip_runner_venv=True, run=runner, env=env, home=home)  # noqa: E701
        except (self_update.SelfUpdateError, ValueError) as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
    else:
        pl_dict = _load_owned_plist(tp := _plist_path(plist_path, home=base_home), "update")
        pl_prog = pl_dict["ProgramArguments"] if (pl_dict.get("Program") is None and _is_worker_prog(pl_dict.get("ProgramArguments"))) else []
        _req(bool(pl_prog), f"LaunchAgent plist invalid or missing worker ProgramArguments: {tp}")
        d_py = Path(os.path.abspath(pl_prog[0]))
        try: target_ver = version if version is not None else self_update.fetch_pypi_version()  # noqa: E701
        except (self_update.SelfUpdateError, ValueError) as exc: raise WorkerServiceError(str(exc)) from exc  # noqa: E701
        inst_env = {**{k: v for k, v in (os.environ if env is None else env).items() if not k.upper().startswith(("PIP_", "PYTHON", "UV_")) and k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}, "PIP_CONFIG_FILE": os.devnull, "PIP_USER": "0", "PYTHONNOUSERSITE": "1", "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1"}
        before_ver = runners._probe_python_version(d_py, run=runner, env=inst_env)
        already_ok = version is None and before_ver is not None and self_update._parse_version(before_ver) >= self_update._parse_version(target_ver)
        inst_argv = None if already_ok else ([str(d_py), "-P", "-m", "pip", "install", "--upgrade", "--no-cache-dir", f"{self_update.PACKAGE_NAME}=={target_ver}"] if _run_cmd([str(d_py), "-P", "-m", "pip", "--version"], run=runner, timeout=15.0, env=inst_env).returncode == 0 else ([uv_bin, "pip", "install", "--python", str(d_py), "--no-cache", "--upgrade", f"{self_update.PACKAGE_NAME}=={target_ver}"] if (uv_bin := shutil.which("uv", path=inst_env.get("PATH"))) else _req(False, f"pip and uv unavailable for worker interpreter {d_py}")))
        proc = None if (not apply or already_ok or inst_argv is None) else _run_cmd(inst_argv, run=runner, timeout=self_update.INSTALLER_TIMEOUT, env=inst_env)
        upd = {"ok": True if proc is None else proc.returncode == 0, "status": ("up_to_date" if already_ok else "dry_run") if proc is None else (("updated" if before_ver != target_ver else "up_to_date") if proc.returncode == 0 else "error"), "current_version": before_ver or "unknown", "new_version": before_ver if already_ok else target_ver, "command": inst_argv, "daemon_python": str(d_py), **({"error": f"worker upgrade failed (exit {proc.returncode})"} if (proc is not None and proc.returncode != 0) else {})}
    base = {"schema_version": SCHEMA_VERSION, "action": "self-update", "host": "local", "dry_run": not apply, "before_version": str(upd.get("current_version") or __version__), "after_version": str(upd.get("new_version") or upd.get("target_version") or __version__), "update": upd}
    if not apply or not upd.get("ok"): return {**base, "ok": bool(upd.get("ok", True)) if not apply else False, "status": "dry_run" if not apply else "error", **({"error": str(upd.get("error") or "self-update failed")} if apply else {}), "restart": None, "service": None}  # noqa: E701
    restart, svc = run_worker_service_restart(plist_path=plist_path, no_launchctl=no_launchctl, run=runner, env=env, home=home), run_worker_service_status(env_file=env_file, plist_path=plist_path, no_launchctl=no_launchctl, run=runner, env=env, home=home)
    ver_mismatch = self_update_fn is None and (not isinstance(svc_ver := svc.get("version"), str) or self_update._parse_version(svc_ver) != self_update._parse_version(base["after_version"]))
    ok = bool(upd.get("ok") and restart.get("ok") and svc.get("healthy") and not ver_mismatch)
    err = f"worker daemon version ({svc.get('version') or 'unknown'}) != expected {base['after_version']}" if ver_mismatch else ("; ".join(svc.get("issues") or ()) or "worker service unhealthy after restart" if not svc.get("healthy") else None)
    return {**base, "ok": ok, "status": str(upd.get("status") or "updated") if ok else ("verification_failed" if ver_mismatch else "unhealthy"), **({"error": err} if err else {}), "restart": restart, "service": svc}
def render_worker_text(report: Mapping[str, Any]) -> str:
    action, lines = str(report.get("action") or "worker"), [f"code-mower worker {report.get('action') or 'worker'} ({report.get('host') or 'local'})"]
    if report.get("error"): return "\n".join([*lines, f"error: {report['error']}"]) + "\n"  # noqa: E701
    if action == "init": lines.extend([f"Mode: {'dry-run (pass --apply to write files)' if report.get('dry_run') else 'applied'}", f"Env file: {report.get('env_file')} (0600, token {report.get('token_action')})", f"Plist: {report.get('plist_path')}", f"Lanes: {', '.join(report.get('lanes') or ())}  Concurrency: {report.get('concurrency')}", f"Control plane: {report.get('control_plane_url') or 'unset'}", f"Railway sync: {report.get('railway_hint')}"])  # noqa: E701
    elif action == "service.status": lines.extend([f"Healthy: {report.get('healthy')}  Version: {report.get('version') or 'unknown'}", f"Plist: {report.get('plist_path')} (exists={report.get('plist_exists')}, ok={report.get('plist_ok')})", f"Env: {report.get('env_file')} (ok={report.get('env_ok')}, token_present={report.get('token_present')})", *(f"warning: {i}" for i in (report.get("issues") or ()))])  # noqa: E701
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
    for name, hlp, specs in (("init", "Initialize 0600 worker.env, install LaunchAgent, and run smoke probes.", (("--control-plane-url", {"default": None}), *lc, *ep, ("--import-env", {"type": Path, "default": None}), ("--rotate-token", {"action": "store_true"}), ("--apply", {"action": "store_true"}), ("--skip-smoke", {"action": "store_true"}), ("--allow-insecure-localhost", {"action": "store_true"}))), ("smoke", "Run isolated provider smoke probes for worker lanes.", (("--lanes", {"default": None}), ("--env-file", {"type": Path, "default": None}), ("--host", {"default": None}), ("--timeout", {"type": float, "default": runners.DEFAULT_SMOKE_TIMEOUT}), ("--json", {"action": "store_true"}))), ("self-update", "Upgrade code-mower and restart the worker LaunchAgent.", (("--version", {"default": None}), ("--host", {"default": None}), *ep, ("--apply", {"action": "store_true"})))):
        p = sub.add_parser(name, help=hlp)
        for fl, kw in specs: p.add_argument(fl, **kw)  # noqa: E701
    svc_sub = sub.add_parser("service", help="Install, inspect, restart, or remove the worker LaunchAgent.").add_subparsers(dest="service_cmd", required=True)
    for name, specs in (("install", (("--control-plane-url", {"default": None}), *lc, *ep, ("--python", {"dest": "python_exe", "type": Path, "default": None}), ("--allow-insecure-localhost", {"action": "store_true"}))), ("status", (("--host", {"default": None}), *ep)), ("restart", (("--plist-path", {"type": Path, "default": None}), ("--host", {"default": None}), ("--no-launchctl", {"action": "store_true"}), ("--json", {"action": "store_true"}))), ("remove", (("--remove-env", {"action": "store_true"}), ("--host", {"default": None}), *ep))):
        p = svc_sub.add_parser(name)
        for fl, kw in specs: p.add_argument(fl, **kw)  # noqa: E701
    args = parser.parse_args(raw)
    action = f"service.{args.service_cmd}" if args.command == "service" else args.command
    dispatch: dict[str, Callable[..., dict[str, Any]]] = {"init": run_worker_init, "smoke": run_worker_smoke, "self-update": run_worker_self_update, "service.install": run_worker_service_install, "service.status": run_worker_service_status, "service.restart": run_worker_service_restart, "service.remove": run_worker_service_remove}
    try: rep = dispatch[action](**{k: v for k, v in vars(args).items() if k not in {"command", "service_cmd", "json"}})  # noqa: E701
    except WorkerServiceError as exc: return _emit({"schema_version": SCHEMA_VERSION, "action": action, "ok": False, "error": str(exc)}, as_json=bool(getattr(args, "json", False)))  # noqa: E701
    return _emit(rep, as_json=bool(getattr(args, "json", False)))
if __name__ == "__main__": raise SystemExit(main())  # noqa: E701
