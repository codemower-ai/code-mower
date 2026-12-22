"""Day-2 fleet upgrade orchestrator for `code-mower upgrade --fleet`."""
from __future__ import annotations
import json, math, os, re, shlex, shutil, signal, socket, subprocess, sys, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from . import doctor_fleet, runners, self_update, worker, worker_service
from .audit_progress import redact_detail
SCHEMA_VERSION, CLOUD_GATE_HEALTH_SCHEMA = "code_mower.fleetUpgrade.v1", doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA
DEFAULT_READYZ_TIMEOUT, DEFAULT_STEP_TIMEOUT, MAX_TIMEOUT, DEFAULT_POLL_INTERVAL = 120.0, self_update.INSTALLER_TIMEOUT, 1200.0, 2.0
_RAILWAY_NAME_RE, _RAILWAY_FAIL_STATES = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"), frozenset({"FAILED", "CRASHED", "CANCELED", "CANCELLED", "REMOVED"})
RunFn, HttpProbeFn, WhichFn, SelfUpdateFn = Callable[..., subprocess.CompletedProcess[str]], Callable[[str, float], tuple[int | None, str, str | None]], Callable[[str], str | None], Callable[..., dict[str, Any]]
class FleetUpgradeError(ValueError):
    """Raised when fleet upgrade inputs are invalid."""
def _bad_str(raw: object) -> bool: return not isinstance(raw, str) or not raw or raw.startswith("-") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw)  # noqa: E704
def _validate_version(raw: str | None) -> str | None:
    if raw is None: return None  # noqa: E701
    if _bad_str(raw): raise FleetUpgradeError(f"invalid --version: {raw!r}")  # noqa: E701
    cleaned = raw[1:] if raw.startswith(("v", "V")) and len(raw) > 1 and raw[1].isdigit() else raw
    try: return self_update.validate_version(cleaned)  # noqa: E701
    except ValueError as exc: raise FleetUpgradeError(f"invalid --version: {raw!r}") from exc  # noqa: E701
def _validate_railway_name(raw: str | None, flag: str) -> str | None:
    if raw is not None and (not isinstance(raw, str) or not _RAILWAY_NAME_RE.fullmatch(raw)): raise FleetUpgradeError(f"invalid {flag}: must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")  # noqa: E701
    return raw
def _validate_control_plane_url(raw: str | None) -> str | None:
    if raw is None: return None  # noqa: E701
    if _bad_str(raw): raise FleetUpgradeError("invalid --control-plane-url")  # noqa: E701
    try: return worker._validate_control_plane_url(raw, allow_insecure_localhost=True)  # noqa: E701
    except (worker.WorkerError, ValueError) as exc: raise FleetUpgradeError(f"invalid --control-plane-url: {exc}") from exc  # noqa: E701
def _validate_worker_hosts(raw_hosts: Sequence[str] | None) -> tuple[str, ...]:
    if raw_hosts is None: return ()  # noqa: E701
    if isinstance(raw_hosts, str): raise FleetUpgradeError("--worker-host entries must be a sequence of host strings")  # noqa: E701
    out: list[str] = []
    for raw in raw_hosts:
        if _bad_str(raw): raise FleetUpgradeError(f"invalid --worker-host: {raw!r}")  # noqa: E701
        if raw != "local":
            try: runners.validate_host(raw)  # noqa: E701
            except runners.RunnerError as exc: raise FleetUpgradeError(str(exc)) from exc  # noqa: E701
        if raw not in out: out.append(raw)  # noqa: E701
    return tuple(out)
def _validate_timeout(raw: float | None, *, label: str = "--timeout", allow_zero: bool = False) -> float | None:
    if raw is None: return None  # noqa: E701
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or (raw < 0 if allow_zero else raw <= 0) or raw > MAX_TIMEOUT: raise FleetUpgradeError(f"{label} must be between 0 and {MAX_TIMEOUT:g} seconds")  # noqa: E701
    return float(raw)
def _redact(raw: str) -> str: return redact_detail(raw)[:200]  # noqa: E704
def _proc_err(proc: subprocess.CompletedProcess[str] | None, err: str | None, label: str) -> str:
    if err: return err  # noqa: E701
    if proc is None: return f"{label} failed"  # noqa: E701
    raw = (proc.stderr or proc.stdout or "").strip()
    return f"{label} failed (exit {proc.returncode})" + (f": {_redact(raw.splitlines()[-1].strip())}" if raw else "")
def _exec_cmd(argv: Sequence[str], *, run: RunFn | None, timeout: float, env: Mapping[str, str] | None = None, kill_pg: bool = False) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    eff_env = dict(env) if env is not None else None
    if kill_pg and run is None and os.name == "posix":
        try:
            proc = subprocess.Popen(list(argv), shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL, env=eff_env, start_new_session=True)
            try: out, err = proc.communicate(timeout=timeout); return subprocess.CompletedProcess(list(argv), proc.returncode, out, err), None  # noqa: E701, E702
            except subprocess.TimeoutExpired:
                try: os.killpg(proc.pid, signal.SIGKILL)  # noqa: E701
                except OSError: proc.kill()  # noqa: E701
                try: proc.communicate(timeout=2.0)  # noqa: E701
                except subprocess.TimeoutExpired: pass  # noqa: E701
                return None, f"{argv[0]} timed out after {timeout:g}s"
        except (OSError, subprocess.SubprocessError) as exc: return None, f"{argv[0]} failed: {exc.__class__.__name__}"  # noqa: E701
    try: return (subprocess.run if run is None else run)(list(argv), shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, **({"env": eff_env} if eff_env is not None else {})), None  # noqa: E701
    except subprocess.TimeoutExpired: return None, f"{argv[0]} timed out after {timeout:g}s"  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return None, f"{argv[0]} failed: {exc.__class__.__name__}"  # noqa: E701
def _parse_json(raw: str | None) -> Any:
    if not raw or not raw.strip(): return None  # noqa: E701
    try: return json.loads(raw)  # noqa: E701
    except (ValueError, RecursionError): return None  # noqa: E701
def _parse_json_dict(raw: str | None) -> dict[str, Any] | None: return parsed if isinstance(parsed := _parse_json(raw), dict) else None  # noqa: E704
def _vers_match(reported: object, expected: str) -> bool:
    if not isinstance(reported, str) or not reported.strip(): return False  # noqa: E701
    try: return self_update._parse_version(reported.strip().lstrip("vV")) == self_update._parse_version(expected)  # noqa: E701
    except ValueError: return False  # noqa: E701
def _parse_iso_ts(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw.strip(): return None  # noqa: E701
    try: return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()  # noqa: E701
    except ValueError: return None  # noqa: E701
def _list_railway_deploys(list_argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str]) -> tuple[list[tuple[str, str, float | None]], str | None]:
    proc, err = _exec_cmd(list_argv, run=run, timeout=timeout, env=env)
    if err or proc is None or proc.returncode != 0: return [], _proc_err(proc, err, "railway deployment list")  # noqa: E701
    parsed = _parse_json(proc.stdout)
    items = parsed if isinstance(parsed, list) else (parsed.get("deployments") if isinstance(parsed, dict) and isinstance(parsed.get("deployments"), list) else None)
    if not items: return [], "railway deployment list returned no deployment entries"  # noqa: E701
    out: list[tuple[str, str, float | None]] = []
    for item in items:
        if not isinstance(item, Mapping) or not isinstance(did := item.get("id"), str) or not did.strip() or not isinstance(st := item.get("status"), str) or not st.strip(): return [], "railway deployment list returned malformed deployment entry"  # noqa: E701
        out.append((did.strip(), st.strip().upper(), _parse_iso_ts(item.get("createdAt") or item.get("created_at"))))
    return out, None
def _wait_railway_deploy(list_argv: Sequence[str], *, prior_ids: frozenset[str], expected_id: str | None, started_at: float, deadline: float, poll_interval: float, run: RunFn, env: Mapping[str, str], monotonic: Callable[[], float], sleep: Callable[[float], None]) -> tuple[bool, str | None, int, str]:
    attempts, reason, explicit_id, tracked_id = 0, "no deployment observed", expected_id, expected_id
    while True:
        if (rem := deadline - monotonic()) <= 0: return False, tracked_id, attempts, f"Railway deployment did not reach SUCCESS after {attempts} poll(s): {reason}"  # noqa: E701
        attempts += 1
        deploys, err = _list_railway_deploys(list_argv, run=run, timeout=min(30.0, rem), env=env)
        target: tuple[str, str] | None = None
        if err is None:
            if explicit_id is not None: target = next(((d, s) for d, s, _ in deploys if d == explicit_id), None)  # noqa: E701
            else:
                raw_unseen = [(d, s, ts) for d, s, ts in deploys if d not in prior_ids]
                if any(ts is None for _, _, ts in raw_unseen): return False, None, attempts, "Railway deployment list omitted createdAt timestamp for unseen deployment"  # noqa: E701
                unseen = [(d, s) for d, s, ts in raw_unseen if ts is not None and ts >= started_at]
                if len(unseen) > 1 or (tracked_id is not None and any(d != tracked_id for d, _ in unseen)): return False, None, attempts, f"ambiguous Railway rollout: {max(len(unseen), 2)} concurrent deployments observed"  # noqa: E701
                if tracked_id is not None: target = next(((d, s) for d, s, _ in deploys if d == tracked_id), None)  # noqa: E701
                elif unseen: target, tracked_id = unseen[0], unseen[0][0]  # noqa: E701
        if target is not None:
            dep_id, status = target
            if status == "SUCCESS": return True, dep_id, attempts, f"deployment {dep_id} reached SUCCESS"  # noqa: E701
            if status in _RAILWAY_FAIL_STATES: return False, dep_id, attempts, f"deployment {dep_id} ended in {status}"  # noqa: E701
            reason = f"deployment {dep_id} status={status}"
        else: reason = err or (f"waiting for deployment {tracked_id}" if tracked_id else "waiting for new deployment")  # noqa: E701
        if (rem := deadline - monotonic()) <= 0: return False, (target[0] if target else tracked_id), attempts, f"Railway deployment did not reach SUCCESS after {attempts} poll(s): {reason}"  # noqa: E701
        sleep(min(poll_interval, rem))
def _host_matches(target: str, reported: str, local_names: frozenset[str]) -> bool:
    if not (rep := reported.strip().lower().rstrip(".")): return False  # noqa: E701
    if local_names: return rep in local_names or rep.split(".", 1)[0] in local_names  # noqa: E701
    key = target.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    return rep == key or ("." not in rep and key.split(".", 1)[0] == rep) or ("." not in key and rep.split(".", 1)[0] == key)
def _workers_converged(workers: object, *, expected_targets: Sequence[tuple[str, str, int | None]], expected_version: str | None, prior_seen: Mapping[tuple[str, str], float], local_names: frozenset[str]) -> tuple[bool, str]:
    if not isinstance(workers, list): return False, "missing per-worker entries"  # noqa: E701
    online = [w for w in workers if isinstance(w, Mapping) and w.get("stale") is not True]
    if expected_version is not None and any(not _vers_match(w.get("version"), expected_version) for w in online): return False, f"online worker version drift vs {expected_version!r}"  # noqa: E701
    used: set[int] = set()
    for orig_h, canon_h, pid in expected_targets:
        l_names = local_names if orig_h == "local" else frozenset()
        idx = next((i for i, w in enumerate(online) if i not in used and _host_matches(canon_h, wh := str(w.get("host") or "").strip().lower().rstrip("."), l_names) and (pid is None or not re.search(r"-[0-9]+\Z", wid := str(w.get("worker_id") or "").strip()) or wid.endswith(f"-{pid}")) and ((wh, wid := str(w.get("worker_id") or "").strip()) not in prior_seen or (isinstance(w.get("last_seen_at"), (int, float)) and float(w["last_seen_at"]) > prior_seen[(wh, wid)]))), None)
        if idx is None: return False, f"upgraded worker {orig_h!r} ({canon_h}) not yet online at {expected_version!r}"  # noqa: E701
        used.add(idx)
    return True, "all upgraded workers online"
def _poll_readyz(readyz_url: str, *, expected_version: str | None, require_version: bool, deadline: float, poll_interval: float, http_probe: HttpProbeFn, monotonic: Callable[[], float], sleep: Callable[[float], None], expected_targets: Sequence[tuple[str, str, int | None]] = (), prior_seen: Mapping[tuple[str, str], float] = {}, worker_token: str | None = None, http_get: worker_service.HttpGetFn | None = None) -> tuple[bool, int, str, bool]:
    attempts, reason, local_names = 0, "no response", frozenset({"local", (hn := socket.gethostname().strip().lower().rstrip(".")), hn.split(".", 1)[0]})
    ws_url, getter = (f"{readyz_url.rsplit('/readyz', 1)[0]}/worker/status" if worker_token else None), (worker_service._default_http_get if http_get is None else http_get)
    while True:
        if (rem := deadline - monotonic()) <= 0: return False, attempts, f"/readyz unhealthy after {attempts} attempt(s): {reason}", False  # noqa: E701
        attempts += 1
        code, body, err = http_probe(readyz_url, min(10.0, rem))
        parsed = _parse_json_dict(body) if (err is None and code == 200) else None
        schema_ok = parsed is not None and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
        health = str(parsed.get("status") or "").strip().lower() if schema_ok and parsed is not None else None
        owner_act = bool(parsed.get("owner_action")) if schema_ok and parsed is not None else False
        rep_ver = parsed.get("version") if (schema_ok and parsed is not None and isinstance(parsed.get("version"), str) and parsed.get("version").strip()) else None
        ver_missing = expected_version is not None and require_version and rep_ver is None
        ver_mismatch = expected_version is not None and rep_ver is not None and not _vers_match(rep_ver, expected_version)
        wp = parsed.get("worker_pool") if (schema_ok and parsed is not None and isinstance(parsed.get("worker_pool"), Mapping)) else None
        wp_on, wp_vers = (wp.get("online_workers") if wp is not None else None), (wp.get("versions") if (wp is not None and isinstance(wp.get("versions"), list)) else None)
        wp_err: str | None = None
        if expected_targets and err is None and code == 200 and schema_ok and health == "ok" and not owner_act and not ver_missing and not ver_mismatch:
            if wp is None or type(wp_on) is not int or wp_on < len(expected_targets) or not wp_vers or any(not isinstance(v, str) or (expected_version is not None and not _vers_match(v, expected_version)) for v in wp_vers):
                wp_err = f"worker_pool waiting for >={len(expected_targets)} online at {expected_version!r} (online={wp_on!r}, versions={wp_vers!r})"
            elif ws_url is not None and worker_token:
                ws_c, ws_b, ws_e = getter(ws_url, {"Authorization": f"Bearer {worker_token}", "Accept": "application/json"}, min(10.0, max(0.1, deadline - monotonic())))
                ws_p = _parse_json_dict(ws_b) if (ws_e is None and ws_c == 200) else None
                ok_w, w_det = _workers_converged(ws_p.get("workers") if ws_p else None, expected_targets=expected_targets, expected_version=expected_version, prior_seen=prior_seen, local_names=local_names) if ws_p else (False, ws_e or f"/worker/status HTTP {ws_c}")
                if not ok_w: wp_err = w_det  # noqa: E701
            else: wp_err = "CODE_MOWER_WORKER_TOKEN is required to verify each upgraded worker via /worker/status"  # noqa: E701
        if err is None and code == 200 and schema_ok and health == "ok" and not owner_act and not ver_missing and not ver_mismatch and wp_err is None: return True, attempts, "/readyz healthy (HTTP 200)", bool(expected_version and rep_ver is not None)  # noqa: E701
        reason = err or (f"HTTP {code}" if code != 200 else ("invalid Cloud Gate health payload" if not schema_ok else ("owner_action required" if owner_act else (f"/readyz omitted version (expected {expected_version!r}; pass --skip-version-check for legacy Cloud Gate)" if ver_missing else (f"version={rep_ver!r} != {expected_version!r}" if ver_mismatch else (wp_err or f"status={health or 'unknown'}"))))))
        if (rem := deadline - monotonic()) <= 0: return False, attempts, f"/readyz unhealthy after {attempts} attempt(s): {reason}", False  # noqa: E701
        sleep(min(poll_interval, rem))
def _local_cli_prefix(*, upd: Mapping[str, Any] | None, which_fn: WhichFn, env: Mapping[str, str], allow_path_fallback: bool = True) -> list[str]:
    if isinstance(upd, Mapping) and isinstance(exe := upd.get("executable"), str) and exe.strip(): return [exe.strip()]  # noqa: E701
    if (argv := self_update._installed_cli_argv(self_update.detect_installation(env=env))) is not None: return argv  # noqa: E701
    return [resolved] if (allow_path_fallback and (resolved := which_fn("code-mower"))) else [sys.executable, "-P", "-m", "code_mower.cli"]
def _worker_cmd(host: str, sub_argv: Sequence[str], *, local_prefix: Sequence[str], connect_timeout: int, remote_prefix: Sequence[str] = ("code-mower",)) -> list[str]: return [*local_prefix, *sub_argv] if host == "local" else ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", "--", host, runners._build_remote_ssh_command([*remote_prefix, *sub_argv])]  # noqa: E704
def _extract_doctor_failed_count(payload: Mapping[str, Any]) -> int | None:
    summary = payload.get("summary")
    for src in ((summary, payload) if isinstance(summary, Mapping) else (payload,)):
        for key in ("failures", "failed"):
            if type(val := src.get(key)) is int and val >= 0: return val  # noqa: E701
    return None
def _smoke_failure_detail(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping) or not isinstance(chks := payload.get("checks"), list): return None  # noqa: E701
    bad = [("malformed:invalid" if not isinstance(c, Mapping) else f"{c.get('provider') or 'unknown'}:{c.get('status') or 'failed'}" + (f" ({_redact(str(c['detail']))})" if c.get("detail") else "")) for c in chks if not isinstance(c, Mapping) or c.get("ok") is not True or (c.get("status") is not None and str(c.get("status")).strip().lower() != "ok")]
    return "; ".join(bad) if bad else None
def _extract_daemon_py(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping): return None  # noqa: E701
    for src in (payload.get("service"), payload.get("update"), payload):
        if isinstance(src, Mapping) and isinstance(dp := src.get("daemon_python"), str) and dp.startswith("/") and not _bad_str(dp): return dp  # noqa: E701
    return None
def _run_worker_json(argv: Sequence[str], *, action: str, expected_version: str | None, expected_url: str | None = None, verify_running: bool = False, label: str, run: RunFn | None, timeout: float, env: Mapping[str, str], kill_pg: bool = False) -> tuple[bool, int | None, str | None, dict[str, Any] | None]:
    proc, err = _exec_cmd(argv, run=run, timeout=timeout, env=env, kill_pg=kill_pg)
    if err is not None or proc is None: return False, None, _proc_err(proc, err, label), None  # noqa: E701
    payload = _parse_json_dict(proc.stdout)
    if proc.returncode != 0 or payload is None or payload.get("ok") is not True:
        if action == "smoke" and (smk_bad := _smoke_failure_detail(payload)): return False, proc.returncode, f"{label} failed: {smk_bad}", payload  # noqa: E701
        return False, proc.returncode, _redact(str(payload["error"])) if (payload and payload.get("error")) else _proc_err(proc, None, label), payload
    if payload.get("action") != action or (payload.get("schema_version") is not None and payload.get("schema_version") != worker_service.SCHEMA_VERSION): return False, proc.returncode, f"{label} returned unexpected payload shape", payload  # noqa: E701
    if action == "service.status":
        if expected_url is not None:
            try: rep_url = _validate_control_plane_url(payload.get("control_plane_url")) if isinstance(payload.get("control_plane_url"), str) else None  # noqa: E701
            except FleetUpgradeError: rep_url = None  # noqa: E701
            if rep_url != expected_url: return False, proc.returncode, f"{label} control_plane_url mismatch (got {payload.get('control_plane_url')!r}, expected {expected_url!r})", payload  # noqa: E701
        if verify_running:
            if payload.get("healthy") is not True or (payload.get("launchctl_checked") is not False and payload.get("running") is not True): return False, proc.returncode, f"{label} unhealthy after upgrade ({_redact('; '.join(str(x) for x in (payload.get('issues') or ())) or 'not running')})", payload  # noqa: E701
            if expected_version is not None and not _vers_match(payload.get("version"), expected_version): return False, proc.returncode, f"{label} version mismatch (got {payload.get('version')!r}, expected {expected_version!r})", payload  # noqa: E701
    if action == "self-update":
        if payload.get("dry_run") is True or str(payload.get("status") or "").strip().lower() == "dry_run": return False, proc.returncode, f"{label} reported dry_run instead of applied update", payload  # noqa: E701
        if isinstance(rst := payload.get("restart"), Mapping) and (rst.get("ok") is False or rst.get("restarted") is False): return False, proc.returncode, f"{label} skipped or failed worker daemon restart", payload  # noqa: E701
        if expected_version is not None and not _vers_match(payload.get("after_version"), expected_version): return False, proc.returncode, f"{label} version mismatch (got {payload.get('after_version')!r}, expected {expected_version!r})", payload  # noqa: E701
    if action == "smoke":
        if smk_bad := _smoke_failure_detail(payload): return False, proc.returncode, f"{label} failed: {smk_bad}", payload  # noqa: E701
        if not isinstance(chks := payload.get("checks"), list) or not chks: return False, proc.returncode, f"{label} reported empty smoke checks", payload  # noqa: E701
        provs = [str(c.get("lane") or c.get("provider") or c.get("name") or "").strip() for c in chks]
        if any(not p for p in provs) or len(set(provs)) != len(provs): return False, proc.returncode, f"{label} smoke checks missing or duplicate provider identity", payload  # noqa: E701
        lanes, smry, strict_s = payload.get("lanes"), payload.get("summary"), (payload.get("schema_version") == worker_service.SCHEMA_VERSION)
        if (strict_s or lanes is not None) and (not isinstance(lanes, list) or not lanes or any(not isinstance(x, str) or not x.strip() for x in lanes) or not {x.strip() for x in lanes}.issubset(set(provs))): return False, proc.returncode, f"{label} smoke report missing required lane check(s)", payload  # noqa: E701
        if (strict_s or smry is not None) and (not isinstance(smry, Mapping) or smry.get("failed") != 0 or smry.get("total") != len(chks) or smry.get("passed") != len(chks)): return False, proc.returncode, f"{label} smoke summary incomplete", payload  # noqa: E701
    return True, 0, None, payload
def run_fleet_upgrade(*, version: str | None = None, local_cli: bool = True, railway_service: str | None = None, railway_env: str | None = None, control_plane_url: str | None = None, worker_hosts: Sequence[str] | None = None, skip_doctor: bool = False, skip_version_check: bool = False, apply: bool = False, timeout: float | None = None, poll_interval: float = DEFAULT_POLL_INTERVAL, run: RunFn | None = None, http_probe: HttpProbeFn | None = None, http_get: worker_service.HttpGetFn | None = None, which: WhichFn | None = None, self_update_fn: SelfUpdateFn | None = None, env: Mapping[str, str] | None = None, monotonic: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    valid_ver = _validate_version(version)
    valid_svc, valid_env = _validate_railway_name(railway_service, "--railway-service"), _validate_railway_name(railway_env, "--railway-env")
    if valid_env is not None and valid_svc is None: raise FleetUpgradeError("--railway-env requires --railway-service")  # noqa: E701
    valid_url, valid_hosts = _validate_control_plane_url(control_plane_url), _validate_worker_hosts(worker_hosts)
    if (valid_svc is not None or valid_hosts) and valid_ver is None: raise FleetUpgradeError("--version is required when upgrading Railway or worker hosts")  # noqa: E701
    if valid_svc is not None and (valid_url is None or valid_env is None): raise FleetUpgradeError("--railway-env and --control-plane-url are required with --railway-service")  # noqa: E701
    explicit_timeout, valid_poll = _validate_timeout(timeout), _validate_timeout(poll_interval, label="poll_interval", allow_zero=True)
    assert valid_poll is not None
    if not any((local_cli, valid_svc, valid_url, valid_hosts, not skip_doctor)): raise FleetUpgradeError("no fleet upgrade steps selected")  # noqa: E701
    step_timeout, readyz_timeout = (explicit_timeout if explicit_timeout is not None else DEFAULT_STEP_TIMEOUT), (explicit_timeout if explicit_timeout is not None else DEFAULT_READYZ_TIMEOUT)
    runner, probe, which_fn, base_env, clock, sleeper = (subprocess.run if run is None else run), (doctor_fleet._default_http_probe if http_probe is None else http_probe), (shutil.which if which is None else which), (os.environ if env is None else env), (time.monotonic if monotonic is None else monotonic), (time.sleep if sleep is None else sleep)
    steps, failed_step, prior_seen, w_tok = [], None, {}, (str(base_env.get(worker.WORKER_TOKEN_ENV_KEY) or "").strip() or None)
    if apply and valid_hosts and valid_url is not None and w_tok is None: raise FleetUpgradeError(f"{worker.WORKER_TOKEN_ENV_KEY} is required in the environment when combining --worker-host with --control-plane-url")  # noqa: E701
    local_prefix, local_env = (_local_cli_prefix(upd=None, which_fn=which_fn, env=base_env) if apply else ["code-mower"]), ({k: v for k, v in base_env.items() if k != "PYTHONPATH"} if apply else base_env)
    def _record(step: dict[str, Any]) -> bool:
        nonlocal failed_step
        steps.append(step)
        if not step.get("ok"): failed_step = str(step.get("step") or "unknown"); return False  # noqa: E701, E702
        return True
    if apply and valid_svc is not None and valid_url is not None and valid_env is not None:
        dom_ok, dom_detail = worker_service._verify_railway_service_matches_url(valid_url, service=valid_svc, environment=valid_env, run=runner, env=base_env, timeout=min(15.0, step_timeout))
        if not dom_ok: _record({"step": "railway", "ok": False, "status": "failed", "command": ["railway", "redeploy", "--service", valid_svc, "--environment", valid_env, "--from-source", "-y", "--json"], "readyz_url": f"{valid_url}/readyz", "error": f"refusing Railway redeploy: {dom_detail}"})  # noqa: E701
    if failed_step is None and apply and valid_hosts and valid_url is not None and w_tok is not None:
        ws_c, ws_b, ws_e = (worker_service._default_http_get if http_get is None else http_get)(f"{valid_url}/worker/status", {"Authorization": f"Bearer {w_tok}", "Accept": "application/json"}, min(10.0, readyz_timeout))
        ws_p = _parse_json_dict(ws_b) if (ws_e is None and ws_c == 200) else None
        if ws_p is None or not isinstance(ws_p.get("workers"), list): _record({"step": "worker_pool", "ok": False, "status": "failed", "worker_status_url": f"{valid_url}/worker/status", "error": f"unable to authenticate /worker/status before upgrade ({ws_e or f'HTTP {ws_c}'})"})  # noqa: E701
        else: prior_seen = {(str(w.get("host") or "").strip().lower().rstrip("."), str(w.get("worker_id") or "").strip()): float(w["last_seen_at"]) for w in ws_p["workers"] if isinstance(w, Mapping) and isinstance(w.get("last_seen_at"), (int, float))}  # noqa: E701
    if failed_step is None and local_cli:
        env_ovr = {"UV_NO_CACHE": "1", "PIP_NO_CACHE_DIR": "1"}
        upd_prefix = _local_cli_prefix(upd=None, which_fn=which_fn, env=base_env, allow_path_fallback=False) if apply else ["code-mower"]
        plan_argv = [*upd_prefix, "self-update", *(["--version", valid_ver] if valid_ver else []), "--skip-runner-venv", "--json"]
        if not apply: _record({"step": "local_cli", "ok": True, "status": "dry_run", "command": plan_argv, "env_overrides": env_ovr})  # noqa: E701
        elif self_update_fn is not None:
            try: upd = self_update_fn(version=valid_ver, dry_run=False, skip_runner_venv=True, run=runner, which=which_fn, env={**base_env, **env_ovr})  # noqa: E701
            except (self_update.SelfUpdateError, ValueError, OSError, subprocess.SubprocessError) as exc: _record({"step": "local_cli", "ok": False, "status": "failed", "command": plan_argv, "error": _redact(str(exc))})  # noqa: E701
            else:
                ok_cli = bool(upd.get("ok")) and (valid_ver is None or _vers_match(upd.get("new_version"), valid_ver))
                if ok_cli: local_prefix = _local_cli_prefix(upd=upd, which_fn=which_fn, env=base_env)  # noqa: E701
                _record({"step": "local_cli", "ok": ok_cli, "status": str(upd.get("status") or ("ok" if ok_cli else "failed")), "command": upd.get("command") if isinstance(upd.get("command"), list) else plan_argv, **({"new_version": upd.get("new_version")} if upd.get("new_version") else {}), **({} if ok_cli else {"error": _redact(str(upd.get("error") or "local CLI self-update failed"))})})
        else:
            proc, err = _exec_cmd(plan_argv, run=run, timeout=step_timeout, env={**local_env, **env_ovr}, kill_pg=True)
            upd = _parse_json_dict(proc.stdout) if (err is None and proc is not None) else None
            ok_cli = err is None and proc is not None and proc.returncode == 0 and upd is not None and upd.get("ok") is True and (valid_ver is None or _vers_match(upd.get("new_version"), valid_ver))
            if ok_cli and upd is not None: local_prefix = _local_cli_prefix(upd=upd, which_fn=which_fn, env=base_env)  # noqa: E701
            err_msg = None if ok_cli else (_redact(str(upd["error"])) if (upd and upd.get("error")) else _proc_err(proc, err, "local CLI self-update"))
            _record({"step": "local_cli", "ok": ok_cli, "status": str((upd or {}).get("status") or ("ok" if ok_cli else "failed")), "command": plan_argv, **({"new_version": upd.get("new_version")} if upd and upd.get("new_version") else {}), **({"error": err_msg} if err_msg else {})})
    if failed_step is None and (valid_svc is not None or valid_url is not None):
        r_flags = ["--service", valid_svc, *(["--environment", valid_env] if valid_env else [])] if valid_svc else []
        redeploy_argv = ["railway", "redeploy", *r_flags, "--from-source", "-y", "--json"] if valid_svc else None
        list_argv = ["railway", "deployment", "list", *r_flags, "--limit", "10", "--json"] if valid_svc else None
        readyz_url, step_name = (f"{valid_url}/readyz" if valid_url else None), ("railway" if valid_svc else "control_plane")
        meta = {**({"command": redeploy_argv} if redeploy_argv else {}), **({"readyz_url": readyz_url} if readyz_url else {})}
        if not apply: _record({"step": step_name, "ok": True, "status": "dry_run", **meta})  # noqa: E701
        else:
            rail_deadline, deploy_ok, dep_id, dep_polls = clock() + (step_timeout if redeploy_argv is not None else readyz_timeout), True, None, 0
            if redeploy_argv is not None and list_argv is not None:
                prior_deploys, prior_err = ([], "Railway timeout expired before baseline check") if (rem0 := rail_deadline - clock()) <= 0 else _list_railway_deploys(list_argv, run=runner, timeout=min(30.0, rem0), env=base_env)
                if prior_err or not prior_deploys: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": f"unable to determine current Railway deployment baseline: {prior_err or 'no deployments'}"})  # noqa: E701
                elif (rem1 := rail_deadline - clock()) <= 0: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": "Railway timeout expired before redeploy"})  # noqa: E701
                else:
                    prior_max_ts = max((ts for _, _, ts in prior_deploys if ts is not None), default=None)
                    started_at = max(float(math.floor(time.time())), prior_max_ts) if prior_max_ts is not None else float(math.floor(time.time()))
                    proc, err = _exec_cmd(redeploy_argv, run=runner, timeout=rem1, env=base_env)
                    if err or proc is None or proc.returncode != 0: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, **({"exit_code": proc.returncode} if proc else {}), "error": _proc_err(proc, err, "railway redeploy")})  # noqa: E701
                    else:
                        redep_json = _parse_json_dict(proc.stdout)
                        exp_id = str(v).strip() if (redep_json and isinstance((v := redep_json.get("id") or redep_json.get("deploymentId")), str) and v.strip()) else None
                        prior_ids = frozenset(d for d, _, _ in prior_deploys)
                        if exp_id is not None and exp_id in prior_ids: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": f"railway redeploy returned stale deployment id {exp_id!r}"})  # noqa: E701
                        else:
                            deploy_ok, dep_id, dep_polls, dep_detail = _wait_railway_deploy(list_argv, prior_ids=prior_ids, expected_id=exp_id, started_at=started_at, deadline=rail_deadline, poll_interval=valid_poll, run=runner, env=base_env, monotonic=clock, sleep=sleeper)
                            if not deploy_ok: _record({"step": step_name, "ok": False, "status": "failed", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls, "error": dep_detail})  # noqa: E701
            if deploy_ok and readyz_url is not None:
                healthy, attempts, detail, ver_ok = _poll_readyz(readyz_url, expected_version=valid_ver, require_version=(not skip_version_check), deadline=rail_deadline, poll_interval=valid_poll, http_probe=probe, monotonic=clock, sleep=sleeper)
                _record({"step": step_name, "ok": healthy, "status": "ok" if healthy else "failed", **meta, **({"deployment_id": dep_id, "deployment_polls": dep_polls} if dep_id else {}), "readyz_attempts": attempts, "version_verified": ver_ok, "detail": detail, **({} if healthy else {"error": detail})})
            elif deploy_ok: _record({"step": step_name, "ok": True, "status": "ok", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls})  # noqa: E701
    connect_timeout, upgraded_targets = max(1, min(int(readyz_timeout), 10)), []
    for host in valid_hosts:
        if failed_step is not None: break  # noqa: E701
        st_sub, upd_sub, smk_sub = ["worker", "service", "status", "--json"], ["worker", "self-update", "--apply", *(["--version", valid_ver] if valid_ver else []), "--json"], ["worker", "smoke", "--json"]
        w_plan = [*((("service.status", False, f"worker service status ({host})", st_sub),) if valid_url is not None else ()), ("self-update", False, f"worker self-update ({host})", upd_sub), ("smoke", False, f"worker smoke ({host})", smk_sub), ("service.status", True, f"worker service verify ({host})", st_sub)]
        step_name, w_env, w_prefix, r_prefix = f"worker:{host}", (local_env if host == "local" else base_env), list(local_prefix), ["code-mower"]
        w_timeout = explicit_timeout if explicit_timeout is not None else (runners.REMOTE_UPGRADE_SSH_TIMEOUT if host != "local" else DEFAULT_STEP_TIMEOUT)
        hn_argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", "--", host, runners._build_remote_ssh_command(["hostname"])] if (host != "local" and valid_url is not None) else None
        if not apply: _record({"step": step_name, "host": host, "ok": True, "status": "dry_run", "commands": [*([hn_argv] if hn_argv else []), *(_worker_cmd(host, s, local_prefix=w_prefix, connect_timeout=connect_timeout) for _, _, _, s in w_plan)]}); continue  # noqa: E701, E702
        w_deadline, cmds, host_pid, canon_host = clock() + w_timeout, [], None, socket.gethostname().strip().lower().rstrip(".")
        if hn_argv is not None:
            cmds.append(hn_argv)
            hp, he = _exec_cmd(hn_argv, run=runner, timeout=min(15.0, max(0.1, w_deadline - clock())), env=w_env)
            if he or hp is None or hp.returncode != 0 or not (canon_host := (hp.stdout or "").strip().splitlines()[0].strip().lower().rstrip(".") if (hp and hp.stdout and hp.stdout.strip()) else ""): _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, "error": _proc_err(hp, he, f"worker hostname ({host})")}); break  # noqa: E701, E702
        for action, verify_run, lbl, sub in w_plan:
            argv = _worker_cmd(host, sub, local_prefix=w_prefix, connect_timeout=connect_timeout, remote_prefix=r_prefix)
            cmds.append(argv)
            if (w_rem := w_deadline - clock()) <= 0: _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, "error": f"{lbl} timed out after {w_timeout:g}s"}); break  # noqa: E701, E702
            ok_w, rc_w, err_w, w_pay = _run_worker_json(argv, action=action, expected_version=valid_ver, expected_url=valid_url, verify_running=verify_run, label=lbl, run=(run if host == "local" else runner), timeout=w_rem, env=w_env, kill_pg=(host == "local"))
            if not ok_w: _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, **({"exit_code": rc_w} if rc_w is not None else {}), "error": err_w}); break  # noqa: E701, E702
            if action == "self-update" and (dp := _extract_daemon_py(w_pay)) is not None:
                if host == "local": w_prefix = [dp, "-P", "-m", "code_mower.cli"]  # noqa: E701
                else: r_prefix = [dp, "-P", "-m", "code_mower.cli"]  # noqa: E701
            elif verify_run and isinstance(w_pay, Mapping) and type(p_val := w_pay.get("pid")) is int and p_val > 0: host_pid = p_val  # noqa: E701
        else: upgraded_targets.append((host, canon_host, host_pid)); _record({"step": step_name, "host": host, "ok": True, "status": "ok", "commands": cmds, "self_update_ok": True, "smoke_ok": True})  # noqa: E701, E702
    if failed_step is None and valid_hosts and valid_url is not None:
        wp_meta = {"readyz_url": f"{valid_url}/readyz", "worker_status_url": f"{valid_url}/worker/status"}
        if not apply: _record({"step": "worker_pool", "ok": True, "status": "dry_run", **wp_meta})  # noqa: E701
        else:
            wp_ok, wp_att, wp_det, _ = _poll_readyz(f"{valid_url}/readyz", expected_version=valid_ver, require_version=(not skip_version_check), deadline=clock() + readyz_timeout, poll_interval=valid_poll, http_probe=probe, monotonic=clock, sleep=sleeper, expected_targets=upgraded_targets, prior_seen=prior_seen, worker_token=w_tok, http_get=http_get)
            _record({"step": "worker_pool", "ok": wp_ok, "status": "ok" if wp_ok else "failed", **wp_meta, "readyz_attempts": wp_att, "detail": wp_det, **({} if wp_ok else {"error": wp_det})})
    if failed_step is None and not skip_doctor:
        doc_argv = [*local_prefix, "doctor", "--fleet", "--json", *(["--target-version", valid_ver] if valid_ver else []), *(["--cloud-gate-url", valid_url] if valid_url else [])]
        if not apply: _record({"step": "doctor", "ok": True, "status": "dry_run", "command": doc_argv})  # noqa: E701
        else:
            proc, err = _exec_cmd(doc_argv, run=runner, timeout=step_timeout, env=local_env)
            doc_json = _parse_json_dict(proc.stdout) if (err is None and proc is not None) else None
            failed_cnt = _extract_doctor_failed_count(doc_json) if doc_json is not None else None
            if err or proc is None: _record({"step": "doctor", "ok": False, "status": "failed", "command": doc_argv, "error": _proc_err(proc, err, "doctor --fleet")})  # noqa: E701
            elif doc_json is None or failed_cnt is None: _record({"step": "doctor", "ok": False, "status": "failed", "command": doc_argv, "exit_code": proc.returncode, "error": _proc_err(proc, None, "doctor --fleet returned invalid JSON")})  # noqa: E701
            elif proc.returncode != 0 or failed_cnt > 0 or str(doc_json.get("status") or "").lower() == "fail": _record({"step": "doctor", "ok": False, "status": "failed", "command": doc_argv, "exit_code": proc.returncode, "failed": failed_cnt, "error": f"doctor --fleet reported {failed_cnt} failure(s) (exit {proc.returncode})"})  # noqa: E701
            else: _record({"step": "doctor", "ok": True, "status": "ok", "command": doc_argv, "exit_code": 0, "failed": 0})  # noqa: E701
    ok = failed_step is None and all(bool(s.get("ok")) for s in steps)
    return {"schema_version": SCHEMA_VERSION, "mode": "apply" if apply else "dry_run", "ok": ok, "status": ("ok" if apply else "dry_run") if ok else "failed", "version": valid_ver, "failed_step": failed_step, "steps": steps}
def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    mode = str(report.get("mode") or "dry_run")
    lines = [f"Code Mower fleet upgrade ({mode}, version={report.get('version') or 'latest'}): {report.get('status')}"]
    for step in report.get("steps") or ():
        if not isinstance(step, Mapping): continue  # noqa: E701
        lines.append(f"  [{str(step.get('status', 'unknown')).upper()}] {step.get('step')}")
        for cmd in ([step["command"]] if isinstance(step.get("command"), list) else []) + [c for c in (step.get("commands") or ()) if isinstance(c, list)]: lines.append(f"    cmd: {shlex.join(str(a) for a in cmd)}")  # noqa: E701
        for k, pfx in (("readyz_url", "readyz"), ("error", "error")):
            if step.get(k): lines.append(f"    {pfx}: {step[k]}")  # noqa: E701
    if mode == "dry_run" and report.get("ok"): lines.append("Next: rerun with --apply to execute these steps.")  # noqa: E701
    return "\n".join(lines) + "\n"
