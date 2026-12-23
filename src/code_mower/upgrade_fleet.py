"""Unified fleet upgrade orchestrator (`code-mower upgrade --fleet`, #1458)."""
from __future__ import annotations
import argparse, http.client, json, math, os, re, ssl, subprocess, sys, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress; from pathlib import Path; from typing import Any, TextIO; from urllib import error as urlerror, request as urlrequest  # noqa: E702
from . import __version__, doctor_fleet, runners, self_update, worker, worker_service
FLEET_UPGRADE_SCHEMA, CLOUD_GATE_HEALTH_SCHEMA, WORKER_STATUS_SCHEMA = "code_mower.upgrade_fleet.v1", "code_mower.githubAppHealth.v1", "code_mower.workerStatus.v1"
DEFAULT_DRAIN_TIMEOUT, MAX_DRAIN_TIMEOUT, MAX_HTTP_BYTES, DEFAULT_HTTP_TIMEOUT, DEFAULT_POLL_INTERVAL, POST_RESUME_WAIT_MAX = 180, 3600, worker.MAX_RESPONSE_BYTES, 15.0, 2.0, 135.0
LOCAL_UPGRADE_TIMEOUT, SSH_UPGRADE_TIMEOUT, SSH_CHECK_TIMEOUT, DOCTOR_TIMEOUT = (2.0 * self_update.INSTALLER_TIMEOUT) + runners.MAX_LOCAL_UPGRADE_SECONDS + 90.0, runners.REMOTE_UPGRADE_SSH_TIMEOUT, 60.0, max(600.0, runners.REMOTE_STATUS_SSH_TIMEOUT + runners.MAX_SMOKE_TIMEOUT + 180.0)
SEMVER_RE, _VERSION_OUT_RE, _TOKEN_SCRUB_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z", re.ASCII), re.compile(r"(?:^|\s)v?((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:\s|$)"), re.compile(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]+\b")
RunFn, HttpRequestFn = Callable[..., subprocess.CompletedProcess[str]], Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int | None, bytes, str | None]]
class FleetUpgradeError(RuntimeError): ...
def validate_semver(raw: str | None) -> str | None: return raw if (raw is None or (isinstance(raw, str) and len(raw) <= 64 and raw == raw.strip() and bool(SEMVER_RE.fullmatch(raw)))) else (_ for _ in ()).throw(FleetUpgradeError(f"invalid --version {raw!r}; expected strict semver X.Y.Z"))  # noqa: E704
def validate_cloud_gate_url(raw: str | None) -> str | None:
    if raw is None: return None  # noqa: E701
    try: return worker._validate_control_plane_url(raw, allow_insecure_localhost=True) if (isinstance(raw, str) and raw.strip()) else (_ for _ in ()).throw(ValueError("--cloud-gate-url must be a non-empty https:// or loopback http:// URL"))  # noqa: E701
    except (worker.WorkerError, ValueError) as exc: raise FleetUpgradeError(str(exc)) from None  # noqa: E701
def parse_worker_hosts(raw_values: Sequence[str] | str | None) -> tuple[str, ...]:
    if raw_values is None: return ()  # noqa: E701
    hosts, seen = [], set()
    for item in ([raw_values] if isinstance(raw_values, str) else list(raw_values)):
        if not isinstance(item, str): raise FleetUpgradeError("--worker-hosts must contain SSH host strings")  # noqa: E701
        for cand in (p.strip() for p in item.split(",") if p.strip()):
            try: valid = runners.validate_host(cand)  # noqa: E701
            except runners.RunnerError as exc: raise FleetUpgradeError(str(exc)) from None  # noqa: E701
            if valid not in seen: seen.add(valid); hosts.append(valid)  # noqa: E701, E702
    return tuple(hosts) if hosts else (_ for _ in ()).throw(FleetUpgradeError("--worker-hosts must specify at least one valid SSH host"))
def validate_drain_timeout(raw: int) -> int: return raw if (type(raw) is int and 1 <= raw <= MAX_DRAIN_TIMEOUT) else (_ for _ in ()).throw(FleetUpgradeError(f"--drain-timeout must be an integer between 1 and {MAX_DRAIN_TIMEOUT} seconds"))  # noqa: E704
def _validate_pos_float(raw: float, label: str) -> float: return float(raw) if (not isinstance(raw, bool) and isinstance(raw, (int, float)) and math.isfinite(raw) and raw > 0) else (_ for _ in ()).throw(FleetUpgradeError(f"{label} must be a positive finite number"))  # noqa: E704
def _sanitize_text(text: str, token: str | None = None) -> str: return (lines[-1] if (lines := [ln.strip() for ln in _TOKEN_SCRUB_RE.sub("[REDACTED]", worker._redact_secret(text, token)).splitlines() if ln.strip()]) else "")[:240]  # noqa: E704
def _resolve_worker_token(*, worker_token_stdin: bool, worker_token_env_file: str | Path | None, cloud_gate_url: str | None = None, env: Mapping[str, str], stdin: TextIO | None) -> tuple[str | None, str]:
    if worker_token_stdin and worker_token_env_file is not None: raise FleetUpgradeError("cannot combine --worker-token-stdin and --worker-token-env-file")  # noqa: E701
    try:
        if worker_token_stdin: return worker_service._read_token_stdin(stdin), "stdin"  # noqa: E701
        if worker_token_env_file is not None or (env_tok := str(env.get(worker.WORKER_TOKEN_ENV_KEY) or "").strip()):
            src, loaded = ("env_file", worker.load_worker_env(worker_token_env_file, env={}, require_token=True)) if worker_token_env_file is not None else ("env", {k: v for k, v in env.items() if k in {worker.CONTROL_PLANE_URL_ENV_KEY, worker_service.CLOUD_GATE_URL_ENV_KEY} and isinstance(v, str)})
            urls = {worker._validate_control_plane_url(raw_u.strip(), allow_insecure_localhost=True) for k in (worker.CONTROL_PLANE_URL_ENV_KEY, worker_service.CLOUD_GATE_URL_ENV_KEY) if isinstance(raw_u := loaded.get(k), str) and raw_u.strip()}
            if len(urls) > 1 or (cloud_gate_url is not None and any(u != cloud_gate_url for u in urls)): raise FleetUpgradeError(f"{src} control-plane URL conflicts with --cloud-gate-url")  # noqa: E701
            return (loaded[worker.WORKER_TOKEN_ENV_KEY] if src == "env_file" else worker._validate_secret_token(env_tok, worker.WORKER_TOKEN_ENV_KEY)), src
    except (worker.WorkerError, worker_service.WorkerServiceError, ValueError) as exc: raise FleetUpgradeError(str(exc)) from None  # noqa: E701
    return None, "missing"
def _default_http_request(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int | None, bytes, str | None]:
    req, opener = urlrequest.Request(url, data=body, method=method, headers=dict(headers)), urlrequest.build_opener(worker._NoRedirectHandler(), urlrequest.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(req, timeout=timeout) as resp: status, raw = int(getattr(resp, "status", 200)), resp.read(MAX_HTTP_BYTES + 1)  # noqa: E701
    except urlerror.HTTPError as exc:
        err_raw = b""
        with suppress(Exception): err_raw = exc.read(MAX_HTTP_BYTES + 1); exc.close()  # noqa: E701, E702
        return int(exc.code), (err_raw if len(err_raw) <= MAX_HTTP_BYTES else b""), None
    except worker.WorkerControlPlaneError as exc: return exc.status_code, b"", str(exc)  # noqa: E701
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc: return None, b"", type(exc).__name__  # noqa: E701
    return (status, b"", f"response exceeded {MAX_HTTP_BYTES} bytes") if len(raw) > MAX_HTTP_BYTES else (status, raw, None)
def _parse_json_dict(raw: bytes | str) -> dict[str, Any] | None:
    try: return p if isinstance(p := (json.loads(t) if (t := (raw.decode("utf-8") if isinstance(raw, bytes) else raw)).strip() else None), dict) else None  # noqa: E701
    except (UnicodeDecodeError, ValueError, RecursionError): return None  # noqa: E701
def _run_subprocess(argv: Sequence[str], *, run: RunFn, timeout: float, token: str | None = None) -> tuple[int | None, str, str | None, bool]:
    sub_env = {k: v for k, v in os.environ.items() if k not in {worker.WORKER_TOKEN_ENV_KEY, "PYTHONPATH"} and (not token or token not in v)}
    try: proc = run(list(argv), shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout, stdin=subprocess.DEVNULL, env=sub_env)  # noqa: E701
    except OSError as exc: return None, "", _sanitize_text(f"{argv[0]} failed ({type(exc).__name__})", token), True  # noqa: E701
    except (subprocess.SubprocessError, UnicodeError) as exc: return None, "", _sanitize_text(f"{argv[0]} failed ({type(exc).__name__})", token), False  # noqa: E701
    return int(proc.returncode), (out := proc.stdout or ""), (_sanitize_text(proc.stderr or out, token) if proc.returncode != 0 else None), False
def _ssh_worker_commands(host: str, version: str | None, cloud_gate_url: str, *, no_downgrade: bool = False, check_control_plane: bool = True, drain_owner: str | None = None) -> tuple[list[str], list[str]]: return tuple(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, runners._build_remote_ssh_command(a)] for a in (["code-mower", "worker", "self-update", "--apply", "--json", *(["--version", version] if version else ()), *(["--no-downgrade"] if (version and no_downgrade) else ()), *(["--require-drain-owner", drain_owner] if drain_owner else ())], ["code-mower", "worker", "service", "status", "--json", *(["--check-control-plane", "--control-plane-url", cloud_gate_url] if check_control_plane else ())]))  # type: ignore[return-value]  # noqa: E704
def _semver_tuple(ver: str) -> tuple[int, int, int]: a, b, c = ver.split("."); return int(a), int(b), int(c)  # noqa: E702, E704
def _verify_remote_worker_status(host: str, status_cmd: list[str], *, cloud_gate_url: str, expected_version: str | None, require_healthy: bool, check_control_plane: bool = True, run: RunFn, token: str | None) -> tuple[bool, str | None, str | None, str | None, bool]:
    rc, out, err, _ = _run_subprocess(status_cmd, run=run, timeout=SSH_CHECK_TIMEOUT, token=token)
    if rc != 0 or (payload := _parse_json_dict(out)) is None or payload.get("action") != "service.status": return False, err or (f"worker status failed on {host} (exit {rc})" if rc != 0 else f"malformed worker status JSON from {host}"), None, None, True  # noqa: E701
    norm_url = raw_url.strip().rstrip("/") if isinstance(raw_url := payload.get("control_plane_url"), str) and raw_url.strip() else None
    cp_ws = cp.get("worker_status") if isinstance(cp := payload.get("control_plane"), Mapping) else None
    if (payload.get("control_plane_ok") if check_control_plane else payload.get("control_plane_auth_ready")) is not True or payload.get("control_plane_url_conflict") is True or norm_url != cloud_gate_url or (not require_healthy and payload.get("running") is not False and isinstance(cp_ws, Mapping) and cp_ws.get("worker_online") is False): return False, f"worker on {host} is not paired or online on control plane {cloud_gate_url}", None, None, True  # noqa: E701
    wid, running = None, (payload.get("running") is not False)
    if not require_healthy and ((running and payload.get("healthy") is not True) or (not running and (payload.get("plist_ok") is False or any(isinstance(i, str) and ("launchctl print failed" in i or "multiple launchd domains" in i) for i in (payload.get("issues") if isinstance(payload.get("issues"), list) else ()))))): return False, f"worker service on {host} is unhealthy or ambiguous across launchd domains", None, None, running  # noqa: E701
    if (raw_wid := payload.get("worker_id")) is not None:
        try: wid = worker.validate_worker_id(raw_wid)  # noqa: E701
        except worker.WorkerError: return False, f"worker status on {host} reported an invalid worker_id", None, None, running  # noqa: E701
        if (token and token in wid) or _TOKEN_SCRUB_RE.search(wid): return False, f"worker status on {host} reported a redacted secret-like worker_id", None, None, running  # noqa: E701
    norm_ver = v if (isinstance(raw_ver := payload.get("version"), str) and (v := raw_ver.strip().lstrip("vV")) and len(v) <= 64 and SEMVER_RE.fullmatch(v)) else None
    if require_healthy:
        if payload.get("ok") is not True or payload.get("healthy") is not True or not running or (payload.get("launchctl_checked") is True and payload.get("running") is not True): return False, f"worker service unhealthy or not running on {host}", None, None, running  # noqa: E701
        if wid is None or (expected_version is not None and norm_ver != expected_version): return False, (f"worker status on {host} did not report a worker_id" if wid is None else f"worker version on {host} ({norm_ver or 'unknown'}) != expected {expected_version}"), None, None, running  # noqa: E701
    return True, None, wid, norm_ver, running
def _check_host_pre_upgrade(host: str, st_cmd: list[str], *, cloud_gate_url: str, version: str | None, explicit_version: bool, check_control_plane: bool, seen_wids: set[str] | list[str], run: RunFn, token: str | None) -> tuple[bool, str | None, str | None, bool]:
    ok, err, wid, ver, running = _verify_remote_worker_status(host, st_cmd, cloud_gate_url=cloud_gate_url, expected_version=None, require_healthy=False, check_control_plane=check_control_plane, run=run, token=token)
    if ok and running and wid is None: return False, f"running worker on {host} did not report a worker_id to verify control-plane pairing", None, True  # noqa: E701
    if ok and version is not None and not explicit_version and (wid is None or ver is None or _semver_tuple(version) < _semver_tuple(ver)): return False, (f"worker status on {host} did not report a worker_id; pass --version {version} explicitly" if wid is None else f"refusing implicit worker update on {host} from {ver or 'unknown'} to {version}; pass --version {version} explicitly"), wid, running  # noqa: E701
    if ok and wid is not None and wid in seen_wids: return False, f"duplicate worker_id {wid!r} across --worker-hosts", wid, running  # noqa: E701
    return ok, err, wid, running
def _check_running_workers_state(st: Mapping[str, Any], target_wids: set[str] | frozenset[str], running_wids: set[str] | frozenset[str], version: str | None, *, explicit_version: bool, require_online: bool = False) -> str | None:
    if not isinstance(ws := st.get("workers"), list) or any(not isinstance(x, Mapping) or not isinstance(x.get("worker_id"), str) for x in ws): return "GET /worker/status reported invalid worker_id entry"  # noqa: E701
    if require_online and (missing := sorted(wid for wid in running_wids if (w := {x["worker_id"]: x for x in ws}.get(wid)) is None or w.get("stale") is not False)): return f"running worker(s) not online on control plane: {', '.join(missing)}"  # noqa: E701
    return None if (version is None or explicit_version) else next((f"refusing implicit worker update: running worker process {w['worker_id']} reports version {pv or 'unknown'} vs target {version}; pass --version {version} explicitly" for w in ws if w["worker_id"] in target_wids and ((pv := (v if (isinstance(raw := w.get("version"), str) and (v := raw.strip().lstrip("vV")) and len(v) <= 64 and SEMVER_RE.fullmatch(v)) else None)) is None or _semver_tuple(version) < _semver_tuple(pv))), None)
def _shares_local_install(py_path: str, *, env: Mapping[str, str], base_home: Path | None) -> tuple[bool, str | None]:
    try: rv = runners.detect_local_runner_venv(env=env, home=base_home)  # noqa: E701
    except runners.RunnerError as exc: return True, f"unable to inspect local shared runner venv ({exc}); rerun with --skip-local"  # noqa: E701
    cli_v, w_v, rv_v = (*(Path(os.path.realpath(str(p.parent.parent))) if (p.parent.parent / "pyvenv.cfg").is_file() else None for p in (Path(sys.executable), Path(os.path.abspath(py_path)))), (Path(os.path.realpath(str(rv))) if rv is not None else None))
    return ((w_v is not None and rv_v is not None and w_v == rv_v) or ((cli_v == w_v) if (cli_v is not None or w_v is not None) else (os.path.realpath(sys.executable) == os.path.realpath(py_path)))), None
def _check_local_worker_conflict(env: Mapping[str, str], *, check_launchd: bool, run: RunFn) -> str | None:
    base_home, conflict_msg = runners._resolve_home(None, env), "local worker LaunchAgent shares this CLI or shared runner Python installation; rerun with --skip-local and upgrade the worker via --worker-hosts or `code-mower worker self-update --apply` while drained"
    if base_home is not None and os.path.lexists(pl_dir := worker_service._plist_path(None, home=base_home).parent):
        if os.path.islink(pl_dir) or not os.path.isdir(pl_dir): return f"invalid LaunchAgents directory ({pl_dir}); rerun with --skip-local"  # noqa: E701
        try: cands = [c for c in sorted(pl_dir.iterdir()) if c.suffix == ".plist"]  # noqa: E701
        except OSError as exc: return f"unable to inspect LaunchAgents directory ({exc}); rerun with --skip-local"  # noqa: E701
        for cand in cands:
            if cand.is_symlink() and cand.name.startswith(worker_service.LAUNCHAGENT_LABEL): return f"symlinked worker LaunchAgent plist ({cand}); rerun with --skip-local after inspecting local worker service"  # noqa: E701
            if not (tp := Path(os.path.realpath(cand)) if cand.is_symlink() else cand).is_file(): continue  # noqa: E701
            _, pl, pl_err = runners._load_plist_checked(tp)
            if pl_err or pl is None:
                if cand.name.startswith(worker_service.LAUNCHAGENT_LABEL): return f"unreadable local worker LaunchAgent plist ({cand}); rerun with --skip-local after inspecting local worker service"  # noqa: E701
                continue
            if pl.get("Label") == worker_service.LAUNCHAGENT_LABEL and not worker_service._is_worker_prog(pl.get("ProgramArguments")): return f"invalid local worker LaunchAgent plist ({cand}); rerun with --skip-local after inspecting local worker service"  # noqa: E701
            if worker_service._is_worker_prog(prog := pl.get("ProgramArguments")) and (sh := _shares_local_install(str(prog[0]), env=env, base_home=base_home))[0]: return sh[1] or conflict_msg  # noqa: E701
    if check_launchd and sys.platform == "darwin":
        for dom in worker_service._launchd_domains():
            rc, out, err, _ = _run_subprocess(["launchctl", "print", f"{dom}/{worker_service.LAUNCHAGENT_LABEL}"], run=run, timeout=15.0)
            if rc == 0:
                l_args = [ln.strip() for ln in m_a.group(1).splitlines() if ln.strip()] if (m_a := worker_service._LAUNCHD_ARGS_RE.search(out)) else []
                if not worker_service._is_worker_prog(l_args): return f"loaded LaunchAgent {worker_service.LAUNCHAGENT_LABEL} in {dom} has unverifiable arguments; rerun with --skip-local"  # noqa: E701
                if (sh := _shares_local_install(str(l_args[0]), env=env, base_home=base_home))[0]: return sh[1] or conflict_msg  # noqa: E701
            elif rc is None or not (rc in {3, 112, 113, 125} or worker_service._NOT_LOADED_RE.search(f"{err or ''}\n{out}") or worker_service._GUI_DOMAIN_UNAVAILABLE_RE.search(f"{err or ''}\n{out}") or (dom.startswith("gui/") and worker_service._is_gui_domain_unavailable(subprocess.CompletedProcess(["launchctl", "print", f"{dom}/{worker_service.LAUNCHAGENT_LABEL}"], rc, out, err or ""), gui_domain=dom, run=run))): return f"unable to inspect launchd domain {dom} for local worker ({err or f'exit {rc}'}); rerun with --skip-local"  # noqa: E701
    return None
def _local_cli_cmd(*args: str) -> list[str]: return [sys.executable, "-P", "-m", "code_mower.cli", *args]  # noqa: E704
def _check_local_downgrade(version: str | None, *, explicit_version: bool, run: RunFn, token: str | None) -> tuple[str | None, str | None]:
    if version is None or explicit_version: return None, None  # noqa: E701
    p_rc, p_out, _, _ = _run_subprocess(_local_cli_cmd("--version"), run=run, timeout=30.0, token=token); probed, cur_clean = (m.group(1) if (p_rc == 0 and (m := _VERSION_OUT_RE.search(p_out)) and len(m.group(1)) <= 64) else None), __version__.strip().lstrip("vV")  # noqa: E702
    return (probed or cur_clean, f"refusing implicit local CLI update from {probed or cur_clean or 'unknown'} to {version}; pass --version {version} explicitly") if (len(cur_clean) > 64 or not SEMVER_RE.fullmatch(cur_clean) or probed is None or _semver_tuple(version) < max(_semver_tuple(cur_clean), _semver_tuple(probed))) else (None, None)
def _step_local_cli(*, apply: bool, version: str | None, explicit_version: bool, skip: bool, earlier_failed: bool, run: RunFn, token: str | None, install_hook: Callable[..., tuple[str, str] | None] | None = None) -> dict[str, Any]:
    if skip or (apply and earlier_failed): return {"step": "local_cli", "ok": True, "status": "skipped", "reason": "--skip-local" if skip else "earlier step failed"}  # noqa: E701
    cmd = _local_cli_cmd("self-update", *(["--version", version] if version else ()), *(["--no-downgrade"] if (version and not explicit_version) else ()))
    if not apply: return {"step": "local_cli", "ok": False, "status": "downgrade_refused", "command": cmd, "current_version": cc or "unknown", "target_version": version, "error": f"refusing implicit local CLI update from {cc or 'unknown'} to {version}; pass --version {version} explicitly"} if (version is not None and not explicit_version and (len(cc := __version__.strip().lstrip("vV")) > 64 or not SEMVER_RE.fullmatch(cc) or _semver_tuple(version) < _semver_tuple(cc))) else {"step": "local_cli", "ok": True, "status": "planned", "current_version": __version__, "target_version": version, "command": cmd}  # noqa: E701
    if (dg := _check_local_downgrade(version, explicit_version=explicit_version, run=run, token=token))[1] is not None: return {"step": "local_cli", "ok": False, "status": "downgrade_refused", "command": cmd, "current_version": dg[0], "target_version": version, "error": dg[1]}  # noqa: E701
    if install_hook is not None and (hk_err := install_hook("start")) is not None: return {"step": "local_cli", "ok": False, "status": hk_err[0], "command": cmd, "error": hk_err[1]}  # noqa: E701
    rc, _, err, not_started = _run_subprocess(cmd, run=run, timeout=LOCAL_UPGRADE_TIMEOUT, token=token)
    if install_hook is not None: install_hook("done", not_started or (type(rc) is int and 0 <= rc < 128))  # noqa: E701
    if rc != 0: return {"step": "local_cli", "ok": False, "status": "failed", "command": cmd, "exit_code": rc, **({"not_started": True} if not_started else {}), "error": err or f"self-update failed (exit {rc})"}  # noqa: E701
    v_rc, v_out, v_err, _ = _run_subprocess(_local_cli_cmd("--version"), run=run, timeout=30.0, token=token)
    if v_rc != 0 or (verified := (m.group(1) if (m := _VERSION_OUT_RE.search(v_out)) else None)) is None: return {"step": "local_cli", "ok": False, "status": "verification_failed", "command": cmd, "exit_code": 0, "error": v_err or "unable to parse version from `code-mower --version`"}  # noqa: E701
    if version is not None and verified != version: return {"step": "local_cli", "ok": False, "status": "version_mismatch", "command": cmd, "exit_code": 0, "verified_version": verified, "target_version": version, "error": f"local CLI version {verified} != expected {version}"}  # noqa: E701
    return {"step": "local_cli", "ok": True, "status": "ok", "command": cmd, "exit_code": 0, "verified_version": verified, "target_version": version}
def _step_cloud_gate(*, cloud_gate_url: str | None, version: str | None, skip: bool, require_worker_api: bool, http_request: HttpRequestFn, http_timeout: float, token: str | None = None) -> tuple[dict[str, Any], str | None]:
    if skip or cloud_gate_url is None: return {"step": "cloud_gate", "ok": True, "status": "skipped", "reason": "--skip-cloud-gate" if skip else "no --cloud-gate-url provided"}, version  # noqa: E701
    code, raw, err = http_request("GET", f"{cloud_gate_url}/readyz", {"Accept": "application/json", "User-Agent": f"code-mower/{__version__}"}, None, http_timeout)
    schema_ok = (body := (_parse_json_dict(raw) if (err is None and code == 200) else None)) is not None and body.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
    health, owner_action = (str(body.get("status") or "").strip().lower() if (schema_ok and body is not None) else None), (bool(body.get("owner_action")) if (schema_ok and body is not None) else False)
    if err is not None or code != 200 or not schema_ok or health != "ok" or owner_action or body is None: return {"step": "cloud_gate", "ok": False, "status": "unhealthy", "url": cloud_gate_url, "http_status": code, "error": f"Cloud Gate /readyz unhealthy ({_sanitize_text(err or (f'HTTP {code}' if code != 200 else ('invalid /readyz schema' if not schema_ok else ('owner_action required' if owner_action else ('status=' + (health or 'unknown'))))), token)})"}, version  # noqa: E701
    current_ver = v if (isinstance(rv := body.get("version"), str) and (v := rv.strip().lstrip("vV")) and len(v) <= 64 and SEMVER_RE.fullmatch(v)) else None
    if require_worker_api and body.get("worker_api_enabled") is False: return {"step": "cloud_gate", "ok": False, "status": "worker_api_disabled", "url": cloud_gate_url, "http_status": code, "current_version": current_ver, "error": "Cloud Gate /readyz reports worker_api_enabled=false"}, version  # noqa: E701
    if version is None: return ({"step": "cloud_gate", "ok": False, "status": "version_unknown", "url": cloud_gate_url, "http_status": code, "current_version": None, "error": "Cloud Gate /readyz did not report a valid semver version; pass --version X.Y.Z"}, None) if current_ver is None else ({"step": "cloud_gate", "ok": True, "status": "ok", "url": cloud_gate_url, "http_status": code, "current_version": current_ver, "target_version": current_ver, "version_matches": True}, current_ver)  # noqa: E701
    if current_ver != version: return {"step": "cloud_gate", "ok": False, "status": "version_mismatch", "url": cloud_gate_url, "http_status": code, "current_version": current_ver, "target_version": version, "version_matches": False, "error": f"Cloud Gate version ({current_ver or 'unknown'}) != target {version}; deploy Cloud Gate before upgrading workers"}, version  # noqa: E701
    return {"step": "cloud_gate", "ok": True, "status": "ok", "url": cloud_gate_url, "http_status": code, "current_version": current_ver, "target_version": version, "version_matches": True}, version
def _fetch_worker_status(cloud_gate_url: str, auth_hdrs: Mapping[str, str], *, http_request: HttpRequestFn, timeout: float, token: str) -> tuple[dict[str, Any] | None, int | None, str | None]:
    code, raw, err = http_request("GET", f"{cloud_gate_url}/worker/status", auth_hdrs, None, timeout); body = _parse_json_dict(raw) if (err is None and code == 200) else None  # noqa: E702
    return (None, code, f"GET /worker/status failed ({_sanitize_text(err or (f'HTTP {code}' if code != 200 else 'invalid /worker/status response'), token)})") if (body is None or body.get("schema") != WORKER_STATUS_SCHEMA or type(inflight := body.get("in_flight_jobs")) is not int or inflight < 0 or not isinstance(body.get("global_draining"), bool) or not isinstance(body.get("draining"), bool)) else (body, 200, None)
def _global_drain_owner(status_json: Mapping[str, Any]) -> tuple[bool, str | None]:
    if not isinstance(dws := status_json.get("draining_workers"), list): return False, None  # noqa: E701
    return next(((True, str(i["requested_by"]) if isinstance(i.get("requested_by"), str) else "") for i in dws if isinstance(i, Mapping) and i.get("worker_id") == "*"), (True, None))
def _remaining_jobs(st: Mapping[str, Any], target_wids: set[str] | frozenset[str] = frozenset()) -> int | None:
    if not isinstance(ws := st.get("workers"), list) or any(not isinstance(w, Mapping) or not isinstance(w.get("worker_id"), str) or not isinstance(w.get("stale"), bool) for w in ws): return None  # noqa: E701
    rel = [w for w in ws if (not w["stale"] or w["worker_id"] in target_wids)]
    return None if any(type(w.get("active_jobs")) is not int or w["active_jobs"] < 0 for w in rel) else max(st["in_flight_jobs"], sum(w["active_jobs"] for w in rel))
def _check_drain_active(cloud_gate_url: str, auth_hdrs: Mapping[str, str], *, run_owner: str, http_request: HttpRequestFn, timeout: float, token: str, require_zero: bool = True, target_wids: set[str] | frozenset[str] = frozenset()) -> tuple[dict[str, Any] | None, bool, str | None]:
    st, _, err = _fetch_worker_status(cloud_gate_url, auth_hdrs, http_request=http_request, timeout=timeout, token=token)
    if st is None: return None, True, err  # noqa: E701
    has_o, owner = _global_drain_owner(st)
    return (st, True, None) if (st["draining"] and st["global_draining"] and has_o and owner == run_owner and (not require_zero or _remaining_jobs(st, target_wids) == 0)) else (None, not (has_o and owner != run_owner), None)
def _wait_worker_pool_ready(cloud_gate_url: str, auth_hdrs: Mapping[str, str], *, expected_worker_ids: Sequence[str], pre_seen_at: Mapping[str, float], resumed_at: float, expected_count: int, expected_version: str | None, check_readyz: bool, timeout: float, http_request: HttpRequestFn, http_timeout: float, poll_interval: float, token: str, clock: Callable[[], float], sleep_fn: Callable[[float], None], replaced_worker_ids: set[str] | frozenset[str] = frozenset()) -> tuple[bool, str | None]:
    hdrs, deadline, last_detail, exp_ids = {"Accept": "application/json", "User-Agent": f"code-mower/{__version__}"}, clock() + timeout, "workers have not rejoined control plane", tuple(expected_worker_ids)
    while True:
        if (rem_t := deadline - clock()) < 0: return False, f"timed out waiting for upgraded workers to rejoin: {last_detail}"  # noqa: E701
        ws, _, ws_err = _fetch_worker_status(cloud_gate_url, auth_hdrs, http_request=http_request, timeout=max(0.1, min(http_timeout, max(rem_t, 0.1))), token=token)
        readyz_ok, status_ok, other_v = not check_readyz, False, set()
        if ws is None: last_detail = ws_err or "GET /worker/status failed"  # noqa: E701
        elif not isinstance(workers := ws.get("workers"), list): last_detail = "GET /worker/status missing workers list"  # noqa: E701
        else:
            by_id, missing = {str(w["worker_id"]): w for w in workers if isinstance(w, Mapping) and isinstance(w.get("worker_id"), str)}, []
            for wid in exp_ids:
                w = by_id.get(wid); seen = w.get("last_seen_at") if w is not None else None  # noqa: E702
                fresh = not isinstance(seen, bool) and isinstance(seen, (int, float)) and math.isfinite(seen) and float(seen) > max(pre_seen_at.get(wid, -math.inf), resumed_at)
                if not (w is not None and w.get("stale") is False and w.get("draining") is False and fresh and (expected_version is None or (isinstance(w.get("version"), str) and w["version"].strip().lstrip("vV") == expected_version))): missing.append(wid)  # noqa: E701
            still_old = [wid for wid in replaced_worker_ids if (rw := by_id.get(wid)) is not None and rw.get("stale") is not True]
            if missing or still_old: last_detail = (f"upgraded worker(s) not online with fresh heartbeat: {', '.join(missing)}" if missing else f"replaced worker(s) still online: {', '.join(sorted(still_old))}")  # noqa: E701
            else: status_ok, other_v = True, {w["version"].strip().lstrip("vV") for wid, w in by_id.items() if wid not in exp_ids and w.get("stale") is False and isinstance(w.get("version"), str) and w["version"].strip()}  # noqa: E701
        if status_ok and check_readyz and (rem_t := deadline - clock()) >= 0:
            code, raw, err = http_request("GET", f"{cloud_gate_url}/readyz", hdrs, None, max(0.1, min(http_timeout, max(rem_t, 0.1))))
            body = _parse_json_dict(raw) if (err is None and code == 200) else None
            schema_ok = body is not None and body.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
            health, wp, gate_ver = (str(body.get("status") or "").strip().lower() if (schema_ok and body is not None) else None), (body.get("worker_pool") if (schema_ok and body is not None and isinstance(body.get("worker_pool"), Mapping)) else None), (v if (schema_ok and body is not None and isinstance(raw_v := body.get("version"), str) and (v := raw_v.strip().lstrip("vV")) and len(v) <= 64 and SEMVER_RE.fullmatch(v)) else None)
            if body is None: last_detail = f"/readyz failed ({_sanitize_text(err or f'HTTP {code}', token)})"  # noqa: E701
            elif not schema_ok or health != "ok" or bool(body.get("owner_action")): last_detail = f"/readyz unhealthy (status={_sanitize_text(health or 'invalid', token)})"  # noqa: E701
            elif expected_version is not None and gate_ver != expected_version: last_detail = f"/readyz version ({gate_ver or 'unknown'}) != target {expected_version}"  # noqa: E701
            elif wp is None: last_detail = "/readyz missing worker_pool data"  # noqa: E701
            else:
                online, versions = wp.get("online_workers"), wp.get("versions"); clean_v = [v.strip().lstrip("vV") for v in versions if isinstance(v, str) and v.strip()] if isinstance(versions, list) else []  # noqa: E702
                if type(online) is int and online >= expected_count and (expected_version is None or (expected_version in clean_v and len(clean_v) == len(versions) and set(clean_v) <= (other_v | {expected_version}))): readyz_ok = True  # noqa: E701
                else: last_detail = f"worker_pool not converged (online={online if type(online) is int else 'invalid'}, expected>={expected_count})"  # noqa: E701
        if (rem := deadline - clock()) >= 0 and status_ok and readyz_ok: return True, None  # noqa: E701
        if rem <= 0: return False, f"timed out waiting for upgraded workers to rejoin: {last_detail}"  # noqa: E701
        sleep_fn(min(poll_interval, rem))
def _step_workers(*, worker_hosts: tuple[str, ...], cloud_gate_url: str | None, token: str | None, token_source: str, apply: bool, version: str | None, explicit_version: bool, skip: bool, skip_cloud_gate: bool, drain_timeout: int, rejoin_timeout: float, http_request: HttpRequestFn, http_timeout: float, poll_interval: float, run: RunFn, clock: Callable[[], float], sleep_fn: Callable[[float], None], on_drained: Callable[[Callable[..., tuple[str, str] | None]], dict[str, Any]] | None = None) -> dict[str, Any]:
    if skip or not worker_hosts: return {"step": "workers", "ok": True, "status": "skipped", "reason": "--skip-workers" if skip else "no --worker-hosts provided"}  # noqa: E701
    assert cloud_gate_url is not None
    if not apply: return {"step": "workers", "ok": True, "status": "planned", "hosts": list(worker_hosts), "target_version": version, "token_source": token_source, "drain_timeout": drain_timeout, **({"warning": "worker bearer token not supplied; --apply will require --worker-token-stdin or --worker-token-env-file"} if token_source == "missing" else {}), "plan": {"drain": {"method": "POST", "url": f"{cloud_gate_url}/worker/drain", "body": {"worker_id": "*", "reason": "upgrade --fleet", "requested_by": "<run-owner>", "if_not_draining": True}}, "poll_status": {"method": "GET", "url": f"{cloud_gate_url}/worker/status", "until": "in_flight_jobs == 0"}, "hosts": [{"host": h, "upgrade_command": u, "verify_command": s} for h in worker_hosts for u, s in (_ssh_worker_commands(h, version, cloud_gate_url, no_downgrade=not explicit_version, check_control_plane=not skip_cloud_gate, drain_owner="<run-owner>"),)], "resume": {"method": "POST", "url": f"{cloud_gate_url}/worker/resume", "body": {"worker_id": "*", "expected_requested_by": "<run-owner>"}}}}  # noqa: E701
    assert token is not None; auth_hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": f"code-mower/{__version__}"}; post_hdrs, run_owner = {**auth_hdrs, "Content-Type": "application/json"}, f"upgrade fleet pid {os.getpid()} seq {time.monotonic_ns() % 1_000_000_000}"  # noqa: E702
    drain_body, resume_body = json.dumps({"worker_id": "*", "reason": "upgrade --fleet", "requested_by": run_owner, "if_not_draining": True}, separators=(",", ":")).encode("utf-8"), json.dumps({"worker_id": "*", "expected_requested_by": run_owner}, separators=(",", ":")).encode("utf-8")
    drain_info, wait_info, host_results, resume_info, upgraded_wids, pre_wids, run_by_host, pre_seen_at, should_resume, drain_confirmed, remote_update_uncertain, step_ok, step_status, step_error, resumed_at = {"ok": False}, {"ok": False, "polls": 0}, [], {"attempted": False, "ok": False}, [], set(), {}, {}, False, False, False, False, "failed", None, None
    for host in worker_hosts:
        paired_ok, pair_err, pre_wid, pre_run = _check_host_pre_upgrade(host, _ssh_worker_commands(host, version, cloud_gate_url, check_control_plane=not skip_cloud_gate)[1], cloud_gate_url=cloud_gate_url, version=version, explicit_version=explicit_version, check_control_plane=not skip_cloud_gate, seen_wids=pre_wids, run=run, token=token)
        if pre_wid is not None: pre_wids.add(pre_wid); (run_by_host.__setitem__(host, pre_wid) if pre_run else run_by_host.pop(host, None))  # noqa: E701, E702
        if paired_ok and version is not None and not explicit_version:
            pr_rc, pr_out, pr_err, _ = _run_subprocess(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, runners._build_remote_ssh_command(["code-mower", "worker", "self-update", "--json", "--version", version, "--no-downgrade"])], run=run, timeout=SSH_CHECK_TIMEOUT, token=token)
            if (pr_j := _parse_json_dict(pr_out)) is None or pr_rc != 0 or pr_j.get("action") != "self-update" or pr_j.get("ok") is not True or pr_j.get("dry_run") is not True: paired_ok, pair_err = False, f"remote worker on {host} cannot enforce --no-downgrade ({(_sanitize_text(pr_j['error'], token) if (pr_j is not None and isinstance(pr_j.get('error'), str) and pr_j['error'].strip()) else None) or pr_err or 'invalid worker self-update dry-run'}); pass --version {version} explicitly"  # noqa: E701
        if not paired_ok: return {"step": "workers", "ok": False, "status": "host_pairing_failed", "hosts": list(worker_hosts), "token_source": token_source, "drain": drain_info, "wait": wait_info, "host_results": [{"host": host, "ok": False, "status": "pairing_failed", "error": pair_err}], "resume": resume_info, "error": pair_err}  # noqa: E701
    try:
        deadline, d_code, should_resume = clock() + float(drain_timeout), None, True
        d_code, d_raw, d_err = http_request("POST", f"{cloud_gate_url}/worker/drain", post_hdrs, drain_body, max(0.1, min(http_timeout, float(drain_timeout))))
        d_json = _parse_json_dict(d_raw) if (d_err is None and d_code in {200, 409}) else None; d_inflight, should_resume = (d_json.get("in_flight_jobs") if d_json is not None else None), (d_code not in {400, 401, 403, 404, 409})  # noqa: E702
        if d_code == 409: d_dr = d_json["draining"] if (d_json is not None and isinstance(d_json.get("draining"), bool)) else None; err_msg = "worker pool already has an active global or per-worker drain; aborting to avoid disrupting another operator's drain"; drain_info, step_status, step_error = {"ok": False, "http_status": 409, "draining": d_dr, "error": err_msg}, "already_draining", err_msg  # noqa: E701, E702
        elif d_err is not None or d_code != 200 or d_json is None or d_json.get("ok") is not True or d_json.get("worker_id") != "*" or d_json.get("draining") is not True or d_json.get("requested_by") != run_owner or type(d_inflight) is not int or d_inflight < 0:
            reason = _sanitize_text(d_err or (f"HTTP {d_code}" if d_code != 200 else "invalid /worker/drain response"), token); drain_info, step_status, step_error = {"ok": False, "http_status": d_code, "error": f"POST /worker/drain failed ({reason})"}, "drain_failed", f"POST /worker/drain failed ({reason})"  # noqa: E702
        else:
            drain_confirmed, drain_info, polls, drained_ok, last_inflight = True, {"ok": True, "http_status": 200, "draining": True, "in_flight_jobs": d_inflight}, 0, False, d_inflight
            while True:
                if (rem_t := deadline - clock()) < 0: step_status, step_error = "drain_timeout", f"timed out after {drain_timeout}s waiting for in_flight_jobs to reach 0 (remaining: {last_inflight})"; wait_info = {"ok": False, "polls": polls, "in_flight_jobs": last_inflight, "error": step_error}; break  # noqa: E701, E702
                polls += 1; s_json, s_code, s_err = _fetch_worker_status(cloud_gate_url, auth_hdrs, http_request=http_request, timeout=max(0.1, min(http_timeout, max(rem_t, 0.1))), token=token)  # noqa: E702
                if s_json is None: step_status, step_error, wait_info = "status_failed", s_err, {"ok": False, "polls": polls, "http_status": s_code, "error": s_err}; break  # noqa: E701, E702
                has_owner, cur_owner = _global_drain_owner(s_json)
                if not (s_json["draining"] and s_json["global_draining"] and has_owner and cur_owner == run_owner):
                    if has_owner and cur_owner != run_owner: should_resume = False  # noqa: E701
                    step_status, step_error = "drain_interrupted", "worker pool global drain lost, unowned, or taken over by another run"; wait_info = {"ok": False, "polls": polls, "in_flight_jobs": s_json["in_flight_jobs"], "error": step_error}; break  # noqa: E702
                if (rem_jobs := _remaining_jobs(s_json, pre_wids)) is None: step_status, step_error = "status_failed", "GET /worker/status reported invalid workers or active_jobs"; wait_info = {"ok": False, "polls": polls, "error": step_error}; break  # noqa: E701, E702
                if (pv_err := _check_running_workers_state(s_json, pre_wids, set(run_by_host.values()), version, explicit_version=explicit_version, require_online=(rem_jobs == 0))) is not None: step_status, step_error = "host_pairing_failed", pv_err; wait_info = {"ok": False, "polls": polls, "error": pv_err}; break  # noqa: E701, E702
                last_inflight, remaining = rem_jobs, deadline - clock()
                if last_inflight == 0 and remaining >= 0: drained_ok, wait_info = True, {"ok": True, "polls": polls, "in_flight_jobs": 0}; break  # noqa: E701, E702
                if remaining <= 0: step_status, step_error = "drain_timeout", f"timed out after {drain_timeout}s waiting for in_flight_jobs to reach 0 (remaining: {last_inflight})"; wait_info = {"ok": False, "polls": polls, "in_flight_jobs": last_inflight, "error": step_error}; break  # noqa: E701, E702
                sleep_fn(min(poll_interval, remaining))
            if drained_ok:
                post_wids: set[str] = set()
                for host in worker_hosts:
                    p_ok, p_err, p_wid, p_run = _check_host_pre_upgrade(host, _ssh_worker_commands(host, version, cloud_gate_url, check_control_plane=not skip_cloud_gate)[1], cloud_gate_url=cloud_gate_url, version=version, explicit_version=explicit_version, check_control_plane=not skip_cloud_gate, seen_wids=post_wids, run=run, token=token)
                    if p_wid is not None: post_wids.add(p_wid); (run_by_host.__setitem__(host, p_wid) if p_run else run_by_host.pop(host, None))  # noqa: E701, E702
                    if not p_ok: host_results.append({"host": host, "ok": False, "status": "pairing_failed", "error": p_err}); step_status, step_error, drained_ok = "host_pairing_failed", p_err, False; break  # noqa: E701, E702
            if drained_ok and on_drained is not None:
                def _local_hook(phase: str, clean: bool = True) -> tuple[str, str] | None:
                    nonlocal should_resume, step_status, step_error, drained_ok, remote_update_uncertain
                    if phase == "done": remote_update_uncertain = remote_update_uncertain and not clean; return None  # noqa: E701, E702
                    if not skip_cloud_gate and not (gc := _step_cloud_gate(cloud_gate_url=cloud_gate_url, version=version, skip=False, require_worker_api=True, http_request=http_request, http_timeout=http_timeout, token=token)[0])["ok"]: step_status, step_error, drained_ok = gc["status"], gc["error"], False; return gc["status"], gc["error"]  # noqa: E701, E702
                    re_st, keep_res, re_err = _check_drain_active(cloud_gate_url, auth_hdrs, run_owner=run_owner, http_request=http_request, timeout=http_timeout, token=token, target_wids=pre_wids | post_wids)
                    if re_st is None: should_resume, step_status, step_error, drained_ok = (should_resume and keep_res), "drain_interrupted", (re_err or "worker pool drain lost before local CLI upgrade"), False; return "drain_interrupted", step_error  # noqa: E701, E702
                    if (pv_err := _check_running_workers_state(re_st, pre_wids | post_wids, set(run_by_host.values()), version, explicit_version=explicit_version, require_online=True)) is not None: step_status, step_error, drained_ok = "host_pairing_failed", pv_err, False; return "host_pairing_failed", pv_err  # noqa: E701, E702
                    remote_update_uncertain = True; return None  # noqa: E702
                if not on_drained(_local_hook).get("ok") and drained_ok: step_status, step_error, drained_ok = "local_cli_failed", "local CLI upgrade failed while workers were drained", False  # noqa: E701
            if drained_ok:
                all_hosts_ok = True
                for idx, host in enumerate(worker_hosts):
                    up_cmd, st_cmd = _ssh_worker_commands(host, version, cloud_gate_url, no_downgrade=not explicit_version, check_control_plane=not skip_cloud_gate, drain_owner=run_owner)
                    if idx > 0 or on_drained is not None or len(worker_hosts) > 1:
                        p_ok, p_err, p_wid, p_run = _check_host_pre_upgrade(host, st_cmd, cloud_gate_url=cloud_gate_url, version=version, explicit_version=explicit_version, check_control_plane=not skip_cloud_gate, seen_wids=upgraded_wids, run=run, token=token)
                        if p_wid is not None: post_wids.add(p_wid); (run_by_host.__setitem__(host, p_wid) if p_run else run_by_host.pop(host, None))  # noqa: E701, E702
                        if not p_ok: host_results.append({"host": host, "ok": False, "status": "pairing_failed", "error": p_err}); all_hosts_ok, step_status, step_error = False, "host_pairing_failed", p_err; break  # noqa: E701, E702
                    if not skip_cloud_gate and not (gc := _step_cloud_gate(cloud_gate_url=cloud_gate_url, version=version, skip=False, require_worker_api=True, http_request=http_request, http_timeout=http_timeout, token=token)[0])["ok"]: all_hosts_ok, step_status, step_error = False, gc["status"], gc["error"]; break  # noqa: E701, E702
                    re_st, keep_res, re_err = _check_drain_active(cloud_gate_url, auth_hdrs, run_owner=run_owner, http_request=http_request, timeout=http_timeout, token=token, target_wids=pre_wids | post_wids)
                    if re_st is None: should_resume = should_resume and keep_res; all_hosts_ok, step_status, step_error = False, "drain_interrupted", re_err or "worker pool drain lost before upgrading next host"; break  # noqa: E701, E702
                    if (pv_err := _check_running_workers_state(re_st, pre_wids | post_wids, set(run_by_host.values()), version, explicit_version=explicit_version, require_online=True)) is not None: host_results.append({"host": host, "ok": False, "status": "pairing_failed", "error": pv_err}); all_hosts_ok, step_status, step_error = False, "host_pairing_failed", pv_err; break  # noqa: E701, E702
                    remote_update_uncertain = True
                    up_rc, up_out, up_err, up_not_started = _run_subprocess(up_cmd, run=run, timeout=SSH_UPGRADE_TIMEOUT, token=token)
                    up_json = _parse_json_dict(up_out); up_valid = up_json is not None and up_json.get("action") == "self-update" and isinstance(up_json.get("ok"), bool)  # noqa: E702
                    if up_not_started or (up_rc is not None and 0 <= up_rc < 128 and up_valid and (up_json.get("ok") is False or up_json.get("dry_run") is False)): remote_update_uncertain = False  # noqa: E701
                    if up_rc != 0 or not up_valid or up_json.get("ok") is not True or up_json.get("dry_run") is not False:
                        msg = (_sanitize_text(up_json["error"], token) if (up_valid and isinstance(up_json.get("error"), str) and up_json["error"].strip()) else None) or up_err or (f"SSH worker self-update failed (exit {up_rc})" if up_rc != 0 else ("remote worker self-update did not confirm apply (dry_run!=false)" if up_valid and up_json.get("ok") is True else "malformed worker self-update JSON"))
                        host_results.append({"host": host, "ok": False, "status": "upgrade_failed", "exit_code": up_rc, "error": msg}); all_hosts_ok, step_status, step_error = False, "host_upgrade_failed", f"worker upgrade failed on {host}: {msg}"; break  # noqa: E702
                    ver_ok, ver_err, wid, _, _ = _verify_remote_worker_status(host, st_cmd, cloud_gate_url=cloud_gate_url, expected_version=version, require_healthy=True, check_control_plane=not skip_cloud_gate, run=run, token=token)
                    if ver_ok and wid in upgraded_wids: ver_ok, ver_err = False, f"duplicate worker_id {wid!r} reported across worker hosts"  # noqa: E701
                    if not ver_ok or wid is None: host_results.append({"host": host, "ok": False, "status": "verify_failed", "error": ver_err}); all_hosts_ok, step_status, step_error = False, "host_verify_failed", f"worker verification failed on {host}: {ver_err}"; break  # noqa: E701, E702
                    run_by_host.pop(host, None); upgraded_wids.append(wid); host_results.append({"host": host, "ok": True, "status": "ok", "worker_id": wid})  # noqa: E702
                if all_hosts_ok:
                    snap, keep_res, snap_err = _check_drain_active(cloud_gate_url, auth_hdrs, run_owner=run_owner, http_request=http_request, timeout=http_timeout, token=token, require_zero=False)
                    sn_workers = snap.get("workers") if (snap is not None and isinstance(snap.get("workers"), list)) else None
                    if snap is None: should_resume = should_resume and keep_res; step_status, step_error = ("status_failed" if snap_err else "drain_interrupted"), (snap_err or "worker pool global drain lost before pre-resume snapshot")  # noqa: E701, E702
                    elif sn_workers is None: step_status, step_error = "status_failed", "pre-resume /worker/status missing workers list"  # noqa: E701
                    else:
                        bad_seen = False
                        for w in (x for x in sn_workers if isinstance(x, Mapping) and isinstance(x.get("worker_id"), str)):
                            if not isinstance(seen := w.get("last_seen_at"), bool) and isinstance(seen, (int, float)) and math.isfinite(seen): pre_seen_at[str(w["worker_id"])] = float(seen)  # noqa: E701
                            elif str(w["worker_id"]) in upgraded_wids: bad_seen = True  # noqa: E701
                        step_ok, step_status, step_error = (False, "status_failed", "pre-resume /worker/status reported invalid last_seen_at for upgraded worker") if bad_seen else (True, "ok", step_error)
    finally:
        try:
            if should_resume and remote_update_uncertain:
                msg = "upgrade subprocess did not terminate cleanly; keeping global drain held for operator inspection"; resume_info, step_ok, step_error = {"attempted": False, "ok": False, "draining": True, "error": msg}, False, (msg if step_error is None else f"{step_error}; {msg}")  # noqa: E702
            elif should_resume:
                r_code, r_raw, r_err = http_request("POST", f"{cloud_gate_url}/worker/resume", post_hdrs, resume_body, http_timeout)
                r_json = _parse_json_dict(r_raw) if (r_err is None and r_code in {200, 409}) else None
                safe_dr, valid_ra = (raw_dr if isinstance(raw_dr := (r_json.get("draining") if r_json is not None else None), bool) else None), (float(raw_ra) if (r_json is not None and not isinstance(raw_ra := r_json.get("resumed_at"), bool) and isinstance(raw_ra, (int, float)) and math.isfinite(raw_ra)) else None)
                if r_err is None and r_code == 200 and r_json is not None and r_json.get("ok") is True and r_json.get("worker_id") == "*" and safe_dr is False and valid_ra is not None: resumed_at, resume_info = valid_ra, {"attempted": True, "ok": True, "http_status": 200, "draining": False}  # noqa: E701
                elif r_code == 409:
                    err_c = str((r_json or {}).get("error") or "")
                    if not drain_confirmed and (err_c == "drain_owner_mismatch" or (err_c == "not_draining" and d_code not in {None, 502, 504})): resume_info = {"attempted": True, "ok": True, "http_status": 409, "draining": safe_dr}  # noqa: E701
                    else: msg = ("timed-out drain request was not yet visible during cleanup; verify /worker/status" if (not drain_confirmed and err_c == "not_draining") else ("global drain was lost before resume" if err_c == "not_draining" else "global drain ownership changed; refused to release another run's drain")); resume_info, step_ok, step_status, step_error = {"attempted": True, "ok": False, "http_status": 409, "draining": safe_dr, "error": msg}, False, ("drain_interrupted" if step_error is None else step_status), (msg if step_error is None else f"{step_error}; {msg}")  # noqa: E701, E702
                else:
                    reason = _sanitize_text(r_err or (f"HTTP {r_code}" if r_code != 200 else ("draining=True" if safe_dr is True else "invalid /worker/resume response")), token); resume_info = {"attempted": True, "ok": False, "http_status": r_code, "draining": safe_dr, "error": f"POST /worker/resume failed ({reason})"}  # noqa: E702
                    step_ok, step_status, step_error = False, ("resume_failed" if step_error is None else step_status), (resume_info["error"] if step_error is None else f"{step_error}; {resume_info['error']}")
        finally:
            if sys.exc_info()[0] is not None and should_resume and not resume_info.get("ok"): print(f"warning: fleet may remain globally drained ({resume_info.get('error') or 'interrupted before resume completed'}); inspect workers and resume when safe", file=sys.stderr)  # noqa: E701
    if step_ok and resumed_at is not None and not (pool_r := _wait_worker_pool_ready(cloud_gate_url, auth_hdrs, expected_worker_ids=upgraded_wids, pre_seen_at=pre_seen_at, resumed_at=resumed_at, expected_count=len(worker_hosts), expected_version=version, check_readyz=not skip_cloud_gate, timeout=rejoin_timeout, http_request=http_request, http_timeout=http_timeout, poll_interval=poll_interval, token=token, clock=clock, sleep_fn=sleep_fn, replaced_worker_ids=(pre_wids | post_wids) - set(upgraded_wids)))[0]: step_ok, step_status, step_error = False, "worker_pool_not_ready", pool_r[1]  # noqa: E701
    return {"step": "workers", "ok": step_ok, "status": step_status, "hosts": list(worker_hosts), "target_version": version, "token_source": token_source, "drain": drain_info, "wait": wait_info, "host_results": host_results, "resume": resume_info, **({"error": step_error} if step_error else {})}
def _step_doctor(*, apply: bool, skip: bool, skip_cloud_gate: bool, earlier_failed: bool, fleet_repos: tuple[str, ...] | None, cloud_gate_url: str | None, gate_app_slug: str | None, version: str | None, run: RunFn, token: str | None) -> dict[str, Any]:
    if skip or earlier_failed: return {"step": "doctor_fleet", "ok": True, "status": "skipped", "reason": "--skip-doctor" if skip else "earlier step failed"}  # noqa: E701
    cmd = _local_cli_cmd("doctor", "--fleet", "--json", *(["--fleet-repos", ",".join(fleet_repos)] if fleet_repos is not None else ()), *(["--cloud-gate-url", ""] if skip_cloud_gate else (["--cloud-gate-url", cloud_gate_url] if cloud_gate_url else [])), *(["--gate-app-slug", gate_app_slug] if (gate_app_slug and not skip_cloud_gate) else ()), *(["--target-version", version] if version else ()))
    if not apply: return {"step": "doctor_fleet", "ok": True, "status": "planned", "command": cmd}  # noqa: E701
    rc, out, err, _ = _run_subprocess(cmd, run=run, timeout=DOCTOR_TIMEOUT, token=token); payload = _parse_json_dict(out)  # noqa: E702
    failed_checks = [{"name": _sanitize_text(str(c.get("name") or "unknown"), token), "message": _sanitize_text(str(c.get("message") or ""), token), **({"remediation": _sanitize_text(str(c["remediation"]), token)} if isinstance(c.get("remediation"), str) and c["remediation"].strip() else {})} for c in (payload.get("checks") if (payload is not None and isinstance(payload.get("checks"), list)) else ()) if isinstance(c, Mapping) and str(c.get("status") or "").strip().lower() == "fail"]
    payload_err = _sanitize_text(payload["error"], token) if (payload is not None and isinstance(payload.get("error"), str) and payload["error"].strip()) else None
    if rc == 0 and payload is not None and payload.get("mode") == "doctor-fleet" and isinstance(payload.get("checks"), list) and isinstance(payload.get("status"), str) and payload["status"].strip().lower() in {doctor_fleet.STATUS_PASS, doctor_fleet.STATUS_WARN} and all(isinstance(c, Mapping) and isinstance(c.get("status"), str) and c["status"].strip().lower() in {doctor_fleet.STATUS_PASS, doctor_fleet.STATUS_WARN, doctor_fleet.STATUS_SKIP} for c in payload["checks"]) and not failed_checks and payload_err is None: return {"step": "doctor_fleet", "ok": True, "status": "ok", "command": cmd, "exit_code": 0}  # noqa: E701
    return {"step": "doctor_fleet", "ok": False, "status": "failed", "command": cmd, "exit_code": rc, **({"failed_checks": failed_checks} if failed_checks else {}), "error": "; ".join(f"{c['name']}: {c['message']}" if c["message"] else c["name"] for c in failed_checks) or payload_err or "; ".join(_sanitize_text(ln, token) for ln in out.splitlines() if ln.strip().startswith("- FAIL ")) or err or (f"doctor --fleet failed (exit {rc})" if rc != 0 else "malformed doctor --fleet JSON output")}
def run_fleet_upgrade(*, apply: bool = False, version: str | None = None, cloud_gate_url: str | None = None, worker_hosts: Sequence[str] | str | None = None, worker_token_stdin: bool = False, worker_token_env_file: str | Path | None = None, drain_timeout: int = DEFAULT_DRAIN_TIMEOUT, rejoin_timeout: float = POST_RESUME_WAIT_MAX, allow_insecure_localhost: bool = False, skip_local: bool = False, skip_cloud_gate: bool = False, skip_workers: bool = False, skip_doctor: bool = False, fleet_repos: Sequence[str] | str | None = None, gate_app_slug: str | None = None, http_timeout: float = DEFAULT_HTTP_TIMEOUT, poll_interval: float = DEFAULT_POLL_INTERVAL, run: RunFn | None = None, http_request: HttpRequestFn | None = None, env: Mapping[str, str] | None = None, stdin: TextIO | None = None, clock: Callable[[], float] | None = None, sleep_fn: Callable[[float], None] | None = None) -> tuple[dict[str, Any], int]:
    target_ver, gate_url, hosts, timeout_s, rejoin_s, req_timeout, poll_s = validate_semver(version), validate_cloud_gate_url(cloud_gate_url), parse_worker_hosts(worker_hosts), validate_drain_timeout(drain_timeout), _validate_pos_float(rejoin_timeout, "rejoin_timeout"), _validate_pos_float(http_timeout, "http_timeout"), _validate_pos_float(poll_interval, "poll_interval")
    eff_env, raw_runner, requester, clk, sleeper = (os.environ if env is None else env), (subprocess.run if run is None else run), (_default_http_request if http_request is None else http_request), (time.monotonic if clock is None else clock), (time.sleep if sleep_fn is None else sleep_fn)
    try: repos, app_slug = (tuple(doctor_fleet._parse_repo_list(fleet_repos)) if fleet_repos is not None else None), (doctor_fleet._validate_app_slug(gate_app_slug) if gate_app_slug is not None else None)  # noqa: E701
    except (ValueError, runners.RunnerError) as exc: raise FleetUpgradeError(str(exc)) from None  # noqa: E701
    active_workers = bool(hosts) and not skip_workers; token, token_source = _resolve_worker_token(worker_token_stdin=worker_token_stdin, worker_token_env_file=worker_token_env_file, cloud_gate_url=gate_url, env=(eff_env if active_workers else {}), stdin=stdin); redact_tok = token or (str(eff_env.get(worker.WORKER_TOKEN_ENV_KEY) or "").strip() or None)  # noqa: E702
    sub_env = {k: v for k, v in eff_env.items() if k not in {worker.WORKER_TOKEN_ENV_KEY, "PYTHONPATH"} and (not redact_tok or redact_tok not in v)}; runner: RunFn = lambda argv, **kw: raw_runner(argv, **{**kw, "env": sub_env})  # noqa: E702, E731
    if active_workers:
        if gate_url is None or (not gate_url.startswith("https://") and not allow_insecure_localhost): raise FleetUpgradeError("--worker-hosts requires --cloud-gate-url for control-plane drain/resume" if gate_url is None else "--cloud-gate-url must use https:// when upgrading remote --worker-hosts")  # noqa: E701
        if (apply and token is None) or (skip_cloud_gate and target_ver is None): raise FleetUpgradeError("worker bearer token is required for --apply with --worker-hosts (pass --worker-token-stdin or --worker-token-env-file)" if (apply and token is None) else "--skip-cloud-gate with --worker-hosts requires explicit --version X.Y.Z")  # noqa: E701
    gate_res, eff_ver = _step_cloud_gate(cloud_gate_url=gate_url, version=target_ver, skip=skip_cloud_gate, require_worker_api=active_workers, http_request=requester, http_timeout=req_timeout, token=redact_tok)
    lw_err = _check_local_worker_conflict(eff_env, check_launchd=bool(apply and (raw_runner is subprocess.run or runners._resolve_home(None, eff_env) is not None)), run=runner) if not skip_local else None; dg_cur, dg_err = (_check_local_downgrade(eff_ver, explicit_version=target_ver is not None, run=runner, token=redact_tok) if (lw_err is None and active_workers and apply and gate_res["ok"] and not skip_local) else (None, None))  # noqa: E702
    if lw_err is not None or dg_err is not None:
        local_res = {"step": "local_cli", "ok": False, "status": "local_worker_conflict" if lw_err else "downgrade_refused", **({"current_version": dg_cur} if dg_err else {}), "target_version": eff_ver, "error": lw_err or dg_err}
        workers_res = {"step": "workers", "ok": True, "status": "skipped", "reason": "earlier step failed"} if (active_workers and apply) else _step_workers(worker_hosts=hosts, cloud_gate_url=gate_url, token=token, token_source=token_source, apply=apply, version=eff_ver, explicit_version=target_ver is not None, skip=skip_workers, skip_cloud_gate=skip_cloud_gate, drain_timeout=timeout_s, rejoin_timeout=rejoin_s, http_request=requester, http_timeout=req_timeout, poll_interval=poll_s, run=runner, clock=clk, sleep_fn=sleeper)
    elif active_workers and apply and gate_res["ok"] and not skip_local:
        local_holder: list[dict[str, Any]] = []; workers_res = _step_workers(worker_hosts=hosts, cloud_gate_url=gate_url, token=token, token_source=token_source, apply=True, version=eff_ver, explicit_version=target_ver is not None, skip=skip_workers, skip_cloud_gate=skip_cloud_gate, drain_timeout=timeout_s, rejoin_timeout=rejoin_s, http_request=requester, http_timeout=req_timeout, poll_interval=poll_s, run=runner, clock=clk, sleep_fn=sleeper, on_drained=lambda hk: (local_holder.append(res := _step_local_cli(apply=True, version=eff_ver, explicit_version=target_ver is not None, skip=False, earlier_failed=False, run=runner, token=redact_tok, install_hook=hk)), res)[1])  # noqa: E702
        local_res = local_holder[0] if local_holder else {"step": "local_cli", "ok": True, "status": "skipped", "reason": "workers drain did not complete"}
    else:
        gate_hk = (lambda ph, _c=True: None if ph == "done" else (None if (gc := _step_cloud_gate(cloud_gate_url=gate_url, version=eff_ver, skip=False, require_worker_api=False, http_request=requester, http_timeout=req_timeout, token=redact_tok)[0])["ok"] else (gc["status"], gc["error"]))) if (apply and gate_res["ok"] and not skip_cloud_gate and gate_url is not None) else None
        local_res = _step_local_cli(apply=apply, version=eff_ver, explicit_version=target_ver is not None, skip=skip_local, earlier_failed=not gate_res["ok"], run=runner, token=redact_tok, install_hook=gate_hk)
        workers_res = ({"step": "workers", "ok": True, "status": "skipped", "reason": "earlier step failed"} if (active_workers and apply and not (local_res["ok"] and gate_res["ok"])) else _step_workers(worker_hosts=hosts, cloud_gate_url=gate_url, token=token, token_source=token_source, apply=apply, version=eff_ver, explicit_version=target_ver is not None, skip=skip_workers, skip_cloud_gate=skip_cloud_gate, drain_timeout=timeout_s, rejoin_timeout=rejoin_s, http_request=requester, http_timeout=req_timeout, poll_interval=poll_s, run=runner, clock=clk, sleep_fn=sleeper))
    steps = [local_res, gate_res, workers_res]; steps.append(_step_doctor(apply=apply, skip=skip_doctor, skip_cloud_gate=skip_cloud_gate, earlier_failed=not all(st["ok"] for st in steps), fleet_repos=repos, cloud_gate_url=gate_url, gate_app_slug=app_slug, version=eff_ver, run=runner, token=redact_tok))  # noqa: E702
    return {"schema": FLEET_UPGRADE_SCHEMA, "mode": "apply" if apply else "dry-run", "ok": (ok := all(st["ok"] for st in steps)), "status": "ok" if ok else "failed", "target_version": eff_ver, "cloud_gate_url": gate_url, "worker_hosts": list(hosts), "steps": steps}, (0 if ok else 1)
def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    lines = [f"Code Mower upgrade --fleet ({report.get('mode')})", f"Status: {report.get('status')}  Target version: {report.get('target_version') or 'latest'}"]
    for st in (s for s in (report.get("steps") or ()) if isinstance(s, Mapping)):
        lines.extend([f"- {str(st.get('status') or 'unknown').upper()} {st.get('step')}" + (f" - {st['error']}" if st.get("error") else (f" ({st['reason']})" if st.get("reason") else "")), *([f"  warning: {st['warning']}"] if st.get("warning") else ()), *([f"  resume: ok={res.get('ok')} draining={res.get('draining')}"] if (st.get("step") == "workers" and isinstance(res := st.get("resume"), Mapping) and res.get("attempted")) else ()), *(f"  fail {fc.get('name')}: {fc.get('message')}" for fc in (st.get("failed_checks") or ()) if st.get("step") == "doctor_fleet" and isinstance(fc, Mapping))])
    return "\n".join([*lines, *(["Next: rerun with --apply to execute the fleet upgrade."] if (report.get("mode") == "dry-run" and report.get("ok")) else ())]) + "\n"
def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower upgrade --fleet", description="Orchestrate local CLI, Cloud Gate verification, drained SSH worker upgrades, and doctor --fleet.", allow_abbrev=False)
    p.add_argument("--fleet", action="store_true"); mode, tok = p.add_mutually_exclusive_group(), p.add_mutually_exclusive_group(); mode.add_argument("--dry-run", action="store_true"); mode.add_argument("--apply", action="store_true"); tok.add_argument("--worker-token-stdin", action="store_true"); tok.add_argument("--worker-token-env-file", type=Path, default=None)  # noqa: E702
    for fl, kw in (("--version", {"default": None}), ("--cloud-gate-url", {"default": None}), ("--worker-hosts", {"action": "append", "default": None}), ("--drain-timeout", {"type": int, "default": DEFAULT_DRAIN_TIMEOUT}), ("--skip-local", {"action": "store_true"}), ("--skip-cloud-gate", {"action": "store_true"}), ("--skip-workers", {"action": "store_true"}), ("--skip-doctor", {"action": "store_true"}), ("--fleet-repos", {"action": "append", "default": None}), ("--gate-app-slug", {"default": None}), ("--json", {"action": "store_true"})): p.add_argument(fl, **kw)  # noqa: E701
    try: args = p.parse_args(argv); report, code = run_fleet_upgrade(apply=bool(args.apply), version=args.version, cloud_gate_url=args.cloud_gate_url, worker_hosts=args.worker_hosts, worker_token_stdin=bool(args.worker_token_stdin), worker_token_env_file=args.worker_token_env_file, drain_timeout=args.drain_timeout, skip_local=bool(args.skip_local), skip_cloud_gate=bool(args.skip_cloud_gate), skip_workers=bool(args.skip_workers), skip_doctor=bool(args.skip_doctor), fleet_repos=args.fleet_repos, gate_app_slug=args.gate_app_slug)  # noqa: E701, E702
    except FleetUpgradeError as exc: print(json.dumps({"schema": FLEET_UPGRADE_SCHEMA, "mode": "apply" if args.apply else "dry-run", "ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr); return 2  # noqa: E701, E702
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_fleet_upgrade_text(report), end="\n" if args.json else ""); return code  # noqa: E702
