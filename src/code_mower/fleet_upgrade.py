"""Day-2 fleet upgrade orchestrator for `code-mower upgrade --fleet`."""
from __future__ import annotations
import ipaddress, json, math, os, re, shlex, shutil, signal, socket, subprocess, sys, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from . import doctor_fleet, runners, self_update, worker, worker_service
from .audit_progress import redact_detail
SCHEMA_VERSION, CLOUD_GATE_HEALTH_SCHEMA = "code_mower.fleetUpgrade.v1", doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA
DEFAULT_READYZ_TIMEOUT, DEFAULT_STEP_TIMEOUT, MAX_TIMEOUT, DEFAULT_POLL_INTERVAL = 120.0, self_update.INSTALLER_TIMEOUT, 1200.0, 2.0
_RAILWAY_NAME_RE, _COMMIT_SHA_RE, _RAILWAY_FAIL_STATES = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"), re.compile(r"\A[0-9a-fA-F]{40}\Z"), frozenset({"FAILED", "CRASHED", "CANCELED", "CANCELLED", "REMOVED"})
RunFn, HttpProbeFn, WhichFn, SelfUpdateFn = Callable[..., subprocess.CompletedProcess[str]], Callable[[str, float], tuple[int | None, str, str | None]], Callable[[str], str | None], Callable[..., dict[str, Any]]
class FleetUpgradeError(ValueError): """Raised when fleet upgrade inputs are invalid."""  # noqa: E701, E704
def _bad_str(raw: object) -> bool: return not isinstance(raw, str) or not raw or raw.startswith("-") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw)  # noqa: E704
def _validate_version(raw: str | None) -> str | None:
    try: return None if raw is None else self_update.validate_version("" if _bad_str(raw) else (raw[1:] if raw.startswith(("v", "V")) and len(raw) > 1 and raw[1].isdigit() else raw))  # noqa: E701
    except ValueError as exc: raise FleetUpgradeError(f"invalid --version: {raw!r}") from exc  # noqa: E701
def _validate_railway_name(raw: str | None, flag: str) -> str | None:
    if raw is not None and (not isinstance(raw, str) or not _RAILWAY_NAME_RE.fullmatch(raw)): raise FleetUpgradeError(f"invalid {flag}: must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")  # noqa: E701
    return raw
def _validate_commit_sha(raw: str | None) -> str | None:
    if raw is not None and (not isinstance(raw, str) or not _COMMIT_SHA_RE.fullmatch(raw)): raise FleetUpgradeError("invalid --railway-commit: must be a 40-character hex commit SHA")  # noqa: E701
    return raw.lower() if raw is not None else None
def _validate_control_plane_url(raw: str | None) -> str | None:
    try: return None if raw is None else worker._validate_control_plane_url("" if _bad_str(raw) else raw, allow_insecure_localhost=True)  # noqa: E701
    except (worker.WorkerError, ValueError) as exc: raise FleetUpgradeError(f"invalid --control-plane-url: {exc}") from exc  # noqa: E701
def _is_loopback_host(url: str) -> bool:
    if (host := (urlsplit(url).hostname or "").strip().lower().rstrip(".")) == "localhost" or host.endswith(".localhost"): return True  # noqa: E701
    try: ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(host.split("%", 1)[0])  # noqa: E701
    except ValueError:
        try: ip = ipaddress.IPv4Address(socket.inet_aton(host))  # noqa: E701
        except OSError: return False  # noqa: E701
    return ip.is_loopback or ip.is_unspecified or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and (ip.ipv4_mapped.is_loopback or ip.ipv4_mapped.is_unspecified))
def _validate_worker_hosts(raw_hosts: Sequence[str] | None) -> tuple[str, ...]:
    if raw_hosts is None: return ()  # noqa: E701
    if isinstance(raw_hosts, str): raise FleetUpgradeError("--worker-host entries must be a sequence of host strings")  # noqa: E701
    out, seen_keys = list[str](), set[str]()
    for raw in raw_hosts:
        if _bad_str(raw): raise FleetUpgradeError(f"invalid --worker-host: {raw!r}")  # noqa: E701
        if raw != "local":
            try: runners.validate_host(raw)  # noqa: E701
            except runners.RunnerError as exc: raise FleetUpgradeError(str(exc)) from exc  # noqa: E701
            if _is_loopback_host(f"https://{raw.rsplit('@', 1)[-1]}"): raise FleetUpgradeError(f"use --worker-host local instead of loopback SSH target: {raw!r}")  # noqa: E701
        norm_key = "local" if raw == "local" else (f"{raw.split('@', 1)[0]}@{raw.rsplit('@', 1)[-1].lower().rstrip('.')}" if "@" in raw else raw.lower().rstrip("."))
        if norm_key in seen_keys: raise FleetUpgradeError(f"duplicate --worker-host target: {raw!r}")  # noqa: E701
        seen_keys.add(norm_key); out.append(raw)  # noqa: E702
    return tuple(out)
def _validate_timeout(raw: float | None, *, label: str = "--timeout", allow_zero: bool = False) -> float | None:
    if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or (raw < 0 if allow_zero else raw <= 0) or raw > MAX_TIMEOUT): raise FleetUpgradeError(f"{label} must be between 0 and {MAX_TIMEOUT:g} seconds")  # noqa: E701
    return None if raw is None else float(raw)
def _redact(raw: str) -> str: return redact_detail(raw)[:200]  # noqa: E704
def _proc_err(proc: subprocess.CompletedProcess[str] | None, err: str | None, label: str) -> str: return (err or f"{label} failed") if (err or proc is None) else (f"{label} failed (exit {proc.returncode})" + (f": {_redact(raw.splitlines()[-1].strip())}" if (raw := (proc.stderr or proc.stdout or "").strip()) else ""))  # noqa: E704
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
    try: return json.loads(raw) if raw and raw.strip() else None  # noqa: E701
    except (ValueError, RecursionError): return None  # noqa: E701
def _parse_json_dict(raw: str | None) -> dict[str, Any] | None: return parsed if isinstance(parsed := _parse_json(raw), dict) else None  # noqa: E704
def _vers_match(reported: object, expected: str) -> bool:
    try: return isinstance(reported, str) and bool(reported.strip()) and self_update._parse_version(reported.strip().lstrip("vV")) == self_update._parse_version(expected)  # noqa: E701
    except ValueError: return False  # noqa: E701
def _parse_iso_ts(raw: object) -> float | None:
    try: return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp() if isinstance(raw, str) and raw.strip() else None  # noqa: E701
    except ValueError: return None  # noqa: E701
def _verify_railway_redeploy_cli(*, run: RunFn, env: Mapping[str, str], timeout: float) -> tuple[bool, str]:
    proc, err = _exec_cmd(["railway", "redeploy", "--help"], run=run, timeout=timeout, env=env)
    return (False, _proc_err(proc, err, "railway redeploy --help")) if (err or proc is None or proc.returncode != 0) else ((False, f"installed railway CLI lacks {', '.join(missing)} on 'railway redeploy' (requires Railway CLI v5+)") if (missing := [f for f in ("--service", "--environment", "--commit", "--json") if f not in f"{proc.stdout or ''}\n{proc.stderr or ''}"]) else (True, ""))
def _list_railway_deploys(list_argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str]) -> tuple[list[tuple[str, str, float | None, str | None]], str | None]:
    proc, err = _exec_cmd(list_argv, run=run, timeout=timeout, env=env)
    if err or proc is None or proc.returncode != 0: return [], _proc_err(proc, err, "railway deployment list")  # noqa: E701
    if not (items := p if isinstance(p := _parse_json(proc.stdout), list) else (p.get("deployments") if isinstance(p, dict) and isinstance(p.get("deployments"), list) else None)): return [], "railway deployment list returned no deployment entries"  # noqa: E701
    out: list[tuple[str, str, float | None, str | None]] = []
    for item in items:
        if not isinstance(item, Mapping) or not isinstance(did := item.get("id"), str) or not did.strip() or not isinstance(st := item.get("status"), str) or not st.strip(): return [], "railway deployment list returned malformed deployment entry"  # noqa: E701
        out.append((did.strip(), st.strip().upper(), _parse_iso_ts(item.get("createdAt") or item.get("created_at")), raw_c.strip().lower() if isinstance(raw_c := (item.get("meta").get("commitHash") if isinstance(item.get("meta"), Mapping) else None) or item.get("commitHash") or item.get("commit"), str) and raw_c.strip() else None))
    return out, None
def _wait_railway_deploy(list_argv: Sequence[str], *, prior_ids: frozenset[str], expected_id: str | None, expected_commit: str, started_at: float, deadline: float, poll_interval: float, run: RunFn, env: Mapping[str, str], monotonic: Callable[[], float], sleep: Callable[[float], None]) -> tuple[bool, str | None, int, str]:
    attempts, reason, explicit_id, tracked_id = 0, "deadline expired", expected_id, expected_id
    while (rem := deadline - monotonic()) > 0:
        attempts += 1; deploys, err = _list_railway_deploys(list_argv, run=run, timeout=min(30.0, rem), env=env); target: tuple[str, str, str | None] | None = None  # noqa: E702
        if err is None:
            if explicit_id is not None: target = next(((d, s, c) for d, s, _, c in deploys if d == explicit_id), None)  # noqa: E701
            else:
                raw_unseen = [(d, s, ts, c) for d, s, ts, c in deploys if d not in prior_ids]
                if any(ts is None for _, _, ts, _ in raw_unseen): return False, None, attempts, "Railway deployment list omitted createdAt timestamp for unseen deployment"  # noqa: E701
                unseen = [(d, s, c) for d, s, ts, c in raw_unseen if ts is not None and ts >= started_at]
                if len(unseen) > 1 or (tracked_id is not None and any(d != tracked_id for d, _, _ in unseen)): return False, None, attempts, f"ambiguous Railway rollout: {max(len(unseen), 2)} concurrent deployments observed"  # noqa: E701
                if tracked_id is not None: target = next(((d, s, c) for d, s, _, c in deploys if d == tracked_id), None)  # noqa: E701
                elif unseen: target, tracked_id = unseen[0], unseen[0][0]  # noqa: E701
        if target is not None:
            dep_id, status, dep_commit = target
            if deploys and deploys[0][0] != dep_id: return False, dep_id, attempts, f"competing Railway deployment {deploys[0][0]} superseded {dep_id}"  # noqa: E701
            if status == "SUCCESS": return (False, dep_id, attempts, f"deployment {dep_id} commit mismatch (got {dep_commit!r}, expected {expected_commit!r})") if dep_commit != expected_commit else (True, dep_id, attempts, f"deployment {dep_id} reached SUCCESS")  # noqa: E701
            if status in _RAILWAY_FAIL_STATES: return False, dep_id, attempts, f"deployment {dep_id} ended in {status}"  # noqa: E701
            reason = f"deployment {dep_id} status={status}"
        else: reason = err or (f"waiting for deployment {tracked_id}" if tracked_id else "waiting for new deployment")  # noqa: E701
        if (rem := deadline - monotonic()) <= 0 or (poll_interval > 0 and rem <= poll_interval): break  # noqa: E701
        sleep(min(poll_interval, rem))
    return False, tracked_id, attempts, f"Railway deployment did not reach SUCCESS after {attempts} poll(s): {reason}"
def _poll_readyz(readyz_url: str, *, expected_version: str | None, require_version: bool, require_workers: bool, deadline: float, poll_interval: float, http_probe: HttpProbeFn, monotonic: Callable[[], float], sleep: Callable[[float], None]) -> tuple[bool, int, str, bool]:
    attempts, reason = 0, "deadline expired"
    while (rem := deadline - monotonic()) > 0:
        attempts += 1; code, body, err = http_probe(readyz_url, min(10.0, rem))  # noqa: E702
        if monotonic() > deadline: reason = "deadline expired"; break  # noqa: E701, E702
        ok_p = parsed if (err is None and code == 200 and (parsed := _parse_json_dict(body)) is not None and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA) else None
        health, owner_act, raw_ver, wp = (str(ok_p.get("status") or "").strip().lower(), bool(ok_p.get("owner_action")), ok_p.get("version"), ok_p.get("worker_pool") if isinstance(ok_p.get("worker_pool"), Mapping) else None) if ok_p is not None else (None, False, None, None)
        rep_ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
        ver_bad = (expected_version is not None and raw_ver is not None and rep_ver is None, expected_version is not None and require_version and raw_ver is None, expected_version is not None and rep_ver is not None and not _vers_match(rep_ver, expected_version))
        workers_bad = require_workers and (wp is None or ok_p is None or (ok_p.get("worker_api_enabled") is not True and (require_version or "worker_api_enabled" in ok_p)))
        if err is None and code == 200 and ok_p is not None and health == "ok" and not owner_act and not any(ver_bad) and not workers_bad: return True, attempts, "/readyz healthy (HTTP 200)", bool(expected_version and rep_ver is not None)  # noqa: E701
        reason = err or (f"HTTP {code}" if code != 200 else ("invalid Cloud Gate health payload" if ok_p is None else ("owner_action required" if owner_act else ("malformed /readyz version field" if ver_bad[0] else (f"/readyz omitted version (expected {expected_version!r}; pass --skip-version-check for legacy Cloud Gate)" if ver_bad[1] else (f"version={rep_ver!r} != {expected_version!r}" if ver_bad[2] else (("/readyz omitted worker_pool (worker state store not configured)" if wp is None else "/readyz does not report worker_api_enabled=true") if workers_bad else f"status={health or 'unknown'}")))))))
        if (rem := deadline - monotonic()) <= 0 or (poll_interval > 0 and rem <= poll_interval): break  # noqa: E701
        sleep(min(poll_interval, rem))
    return False, attempts, f"/readyz unhealthy after {attempts} attempt(s): {reason}", False
def _local_cli_prefix(*, upd: Mapping[str, Any] | None, which_fn: WhichFn, env: Mapping[str, str], allow_path_fallback: bool = True) -> list[str]:
    return [exe.strip()] if (isinstance(upd, Mapping) and isinstance(exe := upd.get("executable"), str) and exe.strip()) else (argv if (argv := self_update._installed_cli_argv(self_update.detect_installation(env=env))) is not None else ([resolved] if (allow_path_fallback and (resolved := which_fn("code-mower"))) else [sys.executable, "-P", "-m", "code_mower.cli"]))
def _shares_cli_env(dp: str, *, active_cli: Sequence[str] | None = None, env: Mapping[str, str]) -> bool:
    dp_bin = os.path.realpath(os.path.dirname(os.path.abspath(dp)))
    dp_pfx, cli_bins, cli_pfxs = (os.path.realpath(os.path.dirname(dp_bin)) if os.path.basename(dp_bin) in {"bin", "Scripts"} else None), {os.path.realpath(os.path.dirname(os.path.abspath(sys.executable)))}, {os.path.realpath(sys.prefix)}
    argv0 = os.path.abspath(sys.argv[0]) if (active_cli is None and sys.argv and sys.argv[0] and (os.path.isabs(sys.argv[0]) or os.path.sep in sys.argv[0]) and os.path.isfile(sys.argv[0])) else None
    for raw in (*(list(active_cli) if active_cli is not None else _local_cli_prefix(upd=None, which_fn=lambda _: None, env=env, allow_path_fallback=False))[:1], argv0, self_update.detect_installation(env=env).executable):
        if not (isinstance(raw, str) and raw and os.path.isabs(raw)): continue  # noqa: E701
        cand: list[str] = []
        if os.path.basename(raw).lower().startswith("python"): cand.append(os.path.realpath(os.path.dirname(os.path.abspath(raw))))  # noqa: E701
        else:
            try:
                with open(os.path.realpath(raw), "rb") as fh: head = fh.readline(256).decode("utf-8", errors="ignore").strip()  # noqa: E701
                if head.startswith("#!") and (sp := shlex.split(head[2:])) and os.path.isabs(sh_e := (sp[1] if os.path.basename(sp[0]) == "env" and len(sp) > 1 else sp[0])) and os.path.basename(sh_e).lower().startswith("python"): cand.append(os.path.realpath(os.path.dirname(os.path.abspath(sh_e))))  # noqa: E701
            except (OSError, ValueError): pass  # noqa: E701
        cli_bins.update(cand); cli_pfxs.update(os.path.realpath(os.path.dirname(b)) for b in cand if os.path.basename(b) in {"bin", "Scripts"})  # noqa: E702
    return dp_bin in cli_bins or (dp_pfx is not None and dp_pfx in cli_pfxs)
def _worker_cmd(host: str, sub_argv: Sequence[str], *, local_prefix: Sequence[str], connect_timeout: int, remote_prefix: Sequence[str] = ("code-mower",)) -> list[str]: return [*local_prefix, *sub_argv] if host == "local" else ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", "--", host, runners._build_remote_ssh_command([*remote_prefix, *sub_argv])]  # noqa: E704
def _smoke_failure_detail(payload: Mapping[str, Any] | None) -> str | None: return "; ".join(bad) if (isinstance(payload, Mapping) and isinstance(chks := payload.get("checks"), list) and (bad := [("malformed:invalid" if not isinstance(c, Mapping) else f"{c.get('provider') or 'unknown'}:{c.get('status') or 'failed'}" + (f" ({_redact(str(c['detail']))})" if c.get("detail") else "")) for c in chks if not isinstance(c, Mapping) or c.get("ok") is not True or (c.get("status") is not None and str(c.get("status")).strip().lower() != "ok")])) else None  # noqa: E704
def _extract_daemon_py(payload: Mapping[str, Any] | None) -> str | None: return next((dp for src in ((payload.get("service"), payload.get("update"), payload) if isinstance(payload, Mapping) else ()) if isinstance(src, Mapping) and isinstance(dp := src.get("daemon_python"), str) and dp.startswith("/") and not any(ord(c) < 32 or ord(c) == 127 for c in dp)), None)  # noqa: E704
def _extract_lanes(payload: Mapping[str, Any] | None) -> tuple[str, ...]: return next((tuple(str(x).strip() for x in ls if isinstance(x, str) and x.strip()) for src in ((payload.get("service"), payload) if isinstance(payload, Mapping) else ()) if isinstance(src, Mapping) and isinstance(ls := src.get("lanes"), list) and ls), ())  # noqa: E704
def _run_worker_json(argv: Sequence[str], *, action: str, expected_version: str | None, expected_url: str | None = None, expected_lanes: Sequence[str] = (), verify_running: bool = False, label: str, run: RunFn | None, timeout: float, env: Mapping[str, str], kill_pg: bool = False) -> tuple[bool, int | None, str | None, dict[str, Any] | None]:
    proc, err = _exec_cmd(argv, run=run, timeout=timeout, env=env, kill_pg=kill_pg)
    if err is not None or proc is None: return False, None, _proc_err(proc, err, label), None  # noqa: E701
    payload = _parse_json_dict(proc.stdout)
    if payload is None or (proc.returncode != 0 and not (action == "service.status" and verify_running and proc.returncode == 1 and payload.get("control_plane_checked") is True and payload.get("control_plane_ok") is False)) or (payload.get("ok") is not True and not (action == "service.status" and verify_running and payload.get("control_plane_checked") is True and payload.get("control_plane_ok") is False)):
        if action == "smoke" and (smk_bad := _smoke_failure_detail(payload)): return False, proc.returncode, f"{label} failed: {smk_bad}", payload  # noqa: E701
        return False, proc.returncode, _redact(str(payload["error"])) if (payload and payload.get("error")) else _proc_err(proc, None, label), payload
    if payload.get("action") != action or (payload.get("schema_version") is not None and payload.get("schema_version") != worker_service.SCHEMA_VERSION): return False, proc.returncode, f"{label} returned unexpected payload shape", payload  # noqa: E701
    def _fail(msg: str) -> tuple[bool, int | None, str | None, dict[str, Any] | None]: return False, proc.returncode, f"{label} {msg}", payload  # noqa: E704
    if action == "service.status":
        try: rep_url = _validate_control_plane_url(payload.get("control_plane_url")) if isinstance(payload.get("control_plane_url"), str) else None  # noqa: E701
        except FleetUpgradeError: rep_url = None  # noqa: E701
        if rep_url is None or (expected_url is not None and rep_url != expected_url): return _fail(f"control_plane_url {'mismatch' if expected_url is not None else 'invalid'} (got {payload.get('control_plane_url')!r}" + (f", expected {expected_url!r})" if expected_url is not None else ")"))  # noqa: E701
        if payload.get("plist_ok") is not True or payload.get("env_ok") is not True or payload.get("token_present") is not True or not _extract_lanes(payload) or _extract_daemon_py(payload) is None: return _fail(f"unusable worker configuration ({_redact('; '.join(str(x) for x in (payload.get('issues') or ())) or 'missing plist/env/token/lanes/daemon_python')})")  # noqa: E701
        if payload.get("launchctl_checked") is not True: return _fail(f"does not support supervised launchctl restart (launchctl_checked={payload.get('launchctl_checked')!r})")  # noqa: E701
        if payload.get("control_plane_url_conflict") is True or payload.get("control_plane_auth_ready") is not True: return _fail("predates v3.0.0 preflight verification or lacks trusted worker.env control_plane_url (upgrade once with `code-mower worker self-update --apply`, then re-run `code-mower upgrade --fleet`)")  # noqa: E701
        if verify_running:
            if payload.get("healthy") is not True or payload.get("running") is not True: return _fail(f"unhealthy after upgrade ({_redact('; '.join(str(x) for x in (payload.get('issues') or ())) or 'not running')})")  # noqa: E701
            if expected_version is not None and not _vers_match(payload.get("version"), expected_version): return _fail(f"version mismatch (got {payload.get('version')!r}, expected {expected_version!r})")  # noqa: E701
            if expected_lanes and not set(expected_lanes).issubset(set(_extract_lanes(payload))): return _fail("dropped configured lane(s) after upgrade")  # noqa: E701
            if expected_url is not None and (not isinstance(wid := payload.get("worker_id"), str) or not wid.strip()): return _fail("did not report worker_id after upgrade")  # noqa: E701
    if action == "self-update":
        if payload.get("dry_run") is True or str(payload.get("status") or "").strip().lower() == "dry_run": return _fail("reported dry_run instead of applied update")  # noqa: E701
        if not (isinstance(rst := payload.get("restart"), Mapping) and rst.get("ok") is True and rst.get("restarted") is True): return _fail("did not confirm worker daemon restart")  # noqa: E701
        if expected_version is not None and not _vers_match(payload.get("after_version"), expected_version): return _fail(f"version mismatch (got {payload.get('after_version')!r}, expected {expected_version!r})")  # noqa: E701
    if action == "smoke":
        if smk_bad := _smoke_failure_detail(payload): return _fail(f"failed: {smk_bad}")  # noqa: E701
        if not isinstance(chks := payload.get("checks"), list) or not chks: return _fail("reported empty smoke checks")  # noqa: E701
        provs = [str(c.get("lane") or c.get("provider") or c.get("name") or "").strip() for c in chks]
        if any(not p for p in provs) or len(set(provs)) != len(provs): return _fail("smoke checks missing or duplicate provider identity")  # noqa: E701
        lanes, smry, strict_s = payload.get("lanes"), payload.get("summary"), (payload.get("schema_version") == worker_service.SCHEMA_VERSION)
        if ((strict_s or lanes is not None) and (not isinstance(lanes, list) or not lanes or any(not isinstance(x, str) or not x.strip() for x in lanes) or not {x.strip() for x in lanes}.issubset(set(provs)))) or (expected_lanes and not set(expected_lanes).issubset(set(provs))): return _fail("smoke report missing configured lane(s)")  # noqa: E701
        if (strict_s or smry is not None) and (not isinstance(smry, Mapping) or smry.get("failed") != 0 or smry.get("total") != len(chks) or smry.get("passed") != len(chks)): return _fail("smoke summary incomplete")  # noqa: E701
    return True, 0, None, payload
def run_fleet_upgrade(*, version: str | None = None, local_cli: bool = True, railway_service: str | None = None, railway_env: str | None = None, railway_commit: str | None = None, control_plane_url: str | None = None, worker_hosts: Sequence[str] | None = None, skip_version_check: bool = False, apply: bool = False, timeout: float | None = None, poll_interval: float = DEFAULT_POLL_INTERVAL, run: RunFn | None = None, http_probe: HttpProbeFn | None = None, which: WhichFn | None = None, self_update_fn: SelfUpdateFn | None = None, env: Mapping[str, str] | None = None, monotonic: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    valid_ver, valid_svc, valid_env, valid_commit = _validate_version(version), _validate_railway_name(railway_service, "--railway-service"), _validate_railway_name(railway_env, "--railway-env"), _validate_commit_sha(railway_commit)
    if (valid_env is not None or valid_commit is not None) and valid_svc is None: raise FleetUpgradeError("--railway-env and --railway-commit require --railway-service")  # noqa: E701
    valid_url, valid_hosts, explicit_timeout, valid_poll = _validate_control_plane_url(control_plane_url), _validate_worker_hosts(worker_hosts), _validate_timeout(timeout), (_validate_timeout(poll_interval, label="poll_interval", allow_zero=True) or 0.0)
    if (valid_svc is not None or valid_hosts) and valid_ver is None: raise FleetUpgradeError("--version is required when upgrading Railway or worker hosts")  # noqa: E701
    if valid_svc is not None and (valid_url is None or valid_env is None or valid_commit is None or skip_version_check): raise FleetUpgradeError("--railway-service requires --railway-env, --railway-commit, --control-plane-url and cannot be combined with --skip-version-check")  # noqa: E701
    if valid_hosts and valid_ver is not None and self_update._parse_version(valid_ver) <= self_update._parse_version("2.3.0"): raise FleetUpgradeError(f"--version {valid_ver} does not support authenticated worker service verification (--check-control-plane requires > 2.3.0)")  # noqa: E701
    if valid_url is not None and any(h != "local" for h in valid_hosts) and _is_loopback_host(valid_url): raise FleetUpgradeError("loopback --control-plane-url cannot be used with remote --worker-host targets")  # noqa: E701
    if not any((local_cli, valid_svc, valid_url, valid_hosts)): raise FleetUpgradeError("no fleet upgrade steps selected")  # noqa: E701
    step_timeout, readyz_timeout = (explicit_timeout if explicit_timeout is not None else DEFAULT_STEP_TIMEOUT), (explicit_timeout if explicit_timeout is not None else DEFAULT_READYZ_TIMEOUT)
    runner, probe, which_fn, base_env, clock, sleeper = (subprocess.run if run is None else run), (doctor_fleet._default_http_probe if http_probe is None else http_probe), (shutil.which if which is None else which), (os.environ if env is None else env), (time.monotonic if monotonic is None else monotonic), (time.sleep if sleep is None else sleep)
    steps, failed_step, local_prefix, local_env = [], None, (_local_cli_prefix(upd=None, which_fn=which_fn, env=base_env) if apply else ["code-mower"]), ({k: v for k, v in base_env.items() if k != "PYTHONPATH"} if apply else base_env)
    def _record(step: dict[str, Any]) -> bool:
        nonlocal failed_step; steps.append(step)  # noqa: E702
        if not step.get("ok"): failed_step = str(step.get("step") or "unknown")  # noqa: E701
        return bool(step.get("ok"))
    connect_timeout, pre_status_cmds, host_prefixes, pre_lanes, pre_py, readyz_ver, exp_host_url, seen_wids, pre_wids = max(1, min(int(readyz_timeout), 10)), {}, {}, {}, {}, valid_ver, valid_url, set[str](), set[str]()
    if apply and valid_svc is not None and valid_url is not None and valid_env is not None and valid_commit is not None:
        dom_ok, dom_detail = worker_service._verify_railway_service_matches_url(valid_url, service=valid_svc, environment=valid_env, run=runner, env=base_env, timeout=min(15.0, step_timeout)) if (cli_chk := _verify_railway_redeploy_cli(run=runner, env=base_env, timeout=min(15.0, step_timeout)))[0] else cli_chk
        if not dom_ok: _record({"step": "railway", "ok": False, "status": "failed", "command": ["railway", "redeploy", "--service", valid_svc, "--environment", valid_env, "--commit", valid_commit, "-y", "--json"], "readyz_url": f"{valid_url}/readyz", "error": f"refusing Railway redeploy: {dom_detail}"})  # noqa: E701
    if failed_step is None and apply and valid_hosts:
        for host in valid_hosts:
            w_to, st_argv, boot_pfx = min(15.0, explicit_timeout if explicit_timeout is not None else (runners.REMOTE_UPGRADE_SSH_TIMEOUT if host != "local" else DEFAULT_STEP_TIMEOUT)), _worker_cmd(host, ["worker", "service", "status", "--json"], local_prefix=local_prefix, connect_timeout=connect_timeout), None
            ok_s, rc_s, err_s, st_pay = _run_worker_json(st_argv, action="service.status", expected_version=valid_ver, expected_url=exp_host_url, verify_running=False, label=f"worker service status ({host})", run=(run if host == "local" else runner), timeout=w_to, env=(local_env if host == "local" else base_env), kill_pg=(host == "local"))
            if not ok_s and isinstance(st_pay, Mapping) and st_pay.get("control_plane_auth_ready") is None and (boot_dp := _extract_daemon_py(st_pay)) is not None and (cand_pfx := [boot_dp, "-P", "-m", "code_mower.cli"]) != (local_prefix if host == "local" else ["code-mower"]):
                boot_pfx, st_argv = cand_pfx, _worker_cmd(host, ["worker", "service", "status", "--json"], local_prefix=(cand_pfx if host == "local" else local_prefix), connect_timeout=connect_timeout, remote_prefix=(cand_pfx if host != "local" else ("code-mower",)))
                ok_s, rc_s, err_s, st_pay = _run_worker_json(st_argv, action="service.status", expected_version=valid_ver, expected_url=exp_host_url, verify_running=False, label=f"worker service status ({host})", run=(run if host == "local" else runner), timeout=w_to, env=(local_env if host == "local" else base_env), kill_pg=(host == "local"))
            pre_status_cmds[host], _ = st_argv, (host_prefixes.__setitem__(host, boot_pfx) if (ok_s and boot_pfx is not None) else None)
            if not ok_s: _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": [st_argv], **({"exit_code": rc_s} if rc_s is not None else {}), "error": err_s}); break  # noqa: E701, E702
            if not isinstance(st_pay, Mapping) or st_pay.get("healthy") is not True or st_pay.get("loaded") is not True or st_pay.get("running") is not True or bool(st_pay.get("issues")): _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": [st_argv], "error": f"worker {host} is not healthy/loaded/running (healthy={st_pay.get('healthy') if isinstance(st_pay, Mapping) else None!r}, loaded={st_pay.get('loaded') if isinstance(st_pay, Mapping) else None!r}, running={st_pay.get('running') if isinstance(st_pay, Mapping) else None!r}; start it with `code-mower worker service restart` before `code-mower upgrade --fleet`)"}); break  # noqa: E701, E702
            if not (p_wid := str(st_pay.get("worker_id") or "").strip()) or p_wid in pre_wids: _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": [st_argv], "error": f"duplicate worker_id {p_wid!r} across --worker-host targets" if p_wid else f"worker {host} did not report worker_id"}); break  # noqa: E701, E702
            pre_wids.add(p_wid)
            if exp_host_url is None and isinstance(st_pay, Mapping) and isinstance(st_pay.get("control_plane_url"), str): exp_host_url = _validate_control_plane_url(st_pay["control_plane_url"])  # noqa: E701
            if exp_host_url is not None and any(h != "local" for h in valid_hosts) and _is_loopback_host(exp_host_url): _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": [st_argv], "error": "refusing loopback control_plane_url for remote worker host"}); break  # noqa: E701, E702
            if ls := _extract_lanes(st_pay): pre_lanes[host] = ls  # noqa: E701
            if dp := _extract_daemon_py(st_pay):
                if host == "local" and _shares_cli_env(dp, env=base_env): _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": [st_argv], "error": f"local worker interpreter ({dp}) shares the active CLI environment; stop the worker before upgrading the CLI or install the worker in a dedicated venv"}); break  # noqa: E701, E702
                pre_py[host] = dp
    if failed_step is None and apply and local_cli and "local" not in valid_hosts and (lp := worker_service._plist_path(None, home=worker_service._home(None, base_env))).exists():
        if isinstance(pl_d := runners._load_plist_checked(lp)[1], Mapping) and pl_d.get("Label") == worker_service.LAUNCHAGENT_LABEL and pl_d.get("Program") is None and worker_service._is_worker_prog(prog := pl_d.get("ProgramArguments")) and _shares_cli_env(os.path.abspath(prog[0]), env=base_env): _record({"step": "local_cli", "ok": False, "status": "failed", "error": f"refusing local CLI upgrade: local LaunchAgent worker ({prog[0]}) shares the active CLI environment (reinstall the worker in a dedicated venv or pass --no-local-cli)"})  # noqa: E701
    def _run_local_cli(*, dry_run_preflight: bool = False) -> None:
        nonlocal local_prefix, readyz_ver
        env_ovr, plan_argv = {"UV_NO_CACHE": "1", "PIP_NO_CACHE_DIR": "1"}, [*(_local_cli_prefix(upd=None, which_fn=which_fn, env=base_env, allow_path_fallback=False) if apply else ["code-mower"]), "self-update", *(["--version", valid_ver] if valid_ver else []), "--skip-runner-venv", *(["--dry-run"] if dry_run_preflight else []), "--json"]
        if not apply: _record({"step": "local_cli", "ok": True, "status": "dry_run", "command": plan_argv, "env_overrides": env_ovr}); return  # noqa: E701, E702
        upd, proc, err = None, None, None
        if self_update_fn is not None:
            try: upd = self_update_fn(version=valid_ver, dry_run=dry_run_preflight, skip_runner_venv=True, run=runner, which=which_fn, env={**base_env, **env_ovr})  # noqa: E701
            except (self_update.SelfUpdateError, ValueError, OSError, subprocess.SubprocessError) as exc: err = _redact(str(exc))  # noqa: E701
        else:
            proc, err = _exec_cmd(plan_argv, run=run, timeout=min(30.0, step_timeout) if dry_run_preflight else step_timeout, env={**local_env, **env_ovr}, kill_pg=True)
            upd = _parse_json_dict(proc.stdout) if (err is None and proc is not None) else None
        try: cli_ver = _validate_version(nv.strip()) if isinstance(upd, Mapping) and isinstance(nv := upd.get("new_version"), str) and nv.strip() else None  # noqa: E701
        except FleetUpgradeError: cli_ver = None  # noqa: E701
        ok_cli = err is None and (proc is None or proc.returncode == 0) and isinstance(upd, Mapping) and upd.get("ok") is True and (dry_run_preflight or (upd.get("dry_run") is not True and upd.get("check_only") is not True and str(upd.get("status") or "").strip().lower() not in {"dry_run", "check", "check_only"} and str(upd.get("action") or "").strip().lower() != "check" and (valid_ver is None or _vers_match(upd.get("new_version"), valid_ver)) and (valid_ver is not None or valid_url is None or skip_version_check or cli_ver is not None)))
        if dry_run_preflight and ok_cli: return  # noqa: E701
        if ok_cli and isinstance(upd, Mapping): local_prefix, readyz_ver = _local_cli_prefix(upd=upd, which_fn=which_fn, env=base_env), (readyz_ver or cli_ver)  # noqa: E701
        err_msg = None if ok_cli else (_redact(str(upd["error"])) if (isinstance(upd, Mapping) and upd.get("error")) else ("local CLI self-update reported dry_run/check_only instead of applied update" if (err is None and (proc is None or proc.returncode == 0) and isinstance(upd, Mapping) and upd.get("ok") is True and (upd.get("dry_run") is True or upd.get("check_only") is True or str(upd.get("status") or "").strip().lower() in {"dry_run", "check", "check_only"} or str(upd.get("action") or "").strip().lower() == "check")) else ("local CLI self-update did not report new_version" if (err is None and (proc is None or proc.returncode == 0) and isinstance(upd, Mapping) and upd.get("ok") is True) else _proc_err(proc, err, "local CLI self-update"))))
        _record({"step": "local_cli", "ok": ok_cli, "status": str((upd or {}).get("status") if isinstance(upd, Mapping) else "") or ("ok" if ok_cli else "failed"), "command": upd.get("command") if (isinstance(upd, Mapping) and isinstance(upd.get("command"), list)) else plan_argv, **({"new_version": upd.get("new_version")} if isinstance(upd, Mapping) and upd.get("new_version") else {}), **({"error": err_msg} if err_msg else {})})
    cli_before_cp, verify_url, plan_cp_url = (local_cli and valid_ver is None), (v_u := valid_url or exp_host_url), (v_u or ("<inferred-control-plane-url>" if (not apply and valid_hosts) else None))
    if failed_step is None and apply and local_cli and not cli_before_cp and (valid_svc is not None or verify_url is not None): _run_local_cli(dry_run_preflight=True)  # noqa: E701
    if failed_step is None and cli_before_cp: _run_local_cli()  # noqa: E701
    if failed_step is None and (valid_svc is not None or plan_cp_url is not None):
        r_flags = ["--service", valid_svc, *(["--environment", valid_env] if valid_env else [])] if valid_svc else []
        redeploy_argv, list_argv = (["railway", "redeploy", *r_flags, "--commit", valid_commit, "-y", "--json"] if (valid_svc and valid_commit) else None), (["railway", "deployment", "list", *r_flags, "--limit", "10", "--json"] if valid_svc else None)
        readyz_url, step_name = (f"{plan_cp_url}/readyz" if plan_cp_url else None), ("railway" if valid_svc else "control_plane")
        meta = {**({"command": redeploy_argv} if redeploy_argv else {}), **({"readyz_url": readyz_url} if readyz_url else {})}
        if not apply: _record({"step": step_name, "ok": True, "status": "dry_run", **meta})  # noqa: E701
        else:
            rail_deadline, deploy_ok, dep_id, dep_polls = clock() + (step_timeout if redeploy_argv is not None else readyz_timeout), True, None, 0
            if redeploy_argv is not None and list_argv is not None and valid_commit is not None:
                prior_deploys, prior_err = ([], "Railway timeout expired before baseline check") if (rem0 := rail_deadline - clock()) <= 0 else _list_railway_deploys(list_argv, run=runner, timeout=min(30.0, rem0), env=base_env)
                if prior_err or not prior_deploys: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": f"unable to determine current Railway deployment baseline: {prior_err or 'no deployments'}"})  # noqa: E701
                elif (rem1 := rail_deadline - clock()) <= 0: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": "Railway timeout expired before redeploy"})  # noqa: E701
                else:
                    started_at, (proc, err) = max(float(math.floor(time.time())), max((ts for _, _, ts, _ in prior_deploys if ts is not None), default=0.0)), _exec_cmd(redeploy_argv, run=runner, timeout=rem1, env=base_env)
                    if err or proc is None or proc.returncode != 0: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, **({"exit_code": proc.returncode} if proc else {}), "error": _proc_err(proc, err, "railway redeploy")})  # noqa: E701
                    else:
                        exp_id, prior_ids = (str(v).strip() if ((rj := _parse_json_dict(proc.stdout)) and isinstance((v := rj.get("id") or rj.get("deploymentId")), str) and v.strip()) else None), frozenset(d for d, _, _, _ in prior_deploys)
                        if exp_id is not None and exp_id in prior_ids: deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": f"railway redeploy returned stale deployment id {exp_id!r}"})  # noqa: E701
                        elif not (deploy_ok := (w_res := _wait_railway_deploy(list_argv, prior_ids=prior_ids, expected_id=exp_id, expected_commit=valid_commit, started_at=started_at, deadline=rail_deadline, poll_interval=valid_poll, run=runner, env=base_env, monotonic=clock, sleep=sleeper))[0]): dep_id, dep_polls = w_res[1], w_res[2]; _record({"step": step_name, "ok": False, "status": "failed", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls, "error": w_res[3]})  # noqa: E701, E702
                        else: dep_id, dep_polls = w_res[1], w_res[2]  # noqa: E701
            if deploy_ok and readyz_url is not None:
                healthy, attempts, detail, ver_ok = _poll_readyz(readyz_url, expected_version=readyz_ver, require_version=(not skip_version_check), require_workers=bool(valid_hosts), deadline=rail_deadline, poll_interval=valid_poll, http_probe=probe, monotonic=clock, sleep=sleeper)
                if healthy and list_argv is not None and dep_id is not None and valid_commit is not None:
                    post_d, post_e = ([], "Railway timeout expired before post-readyz verification") if (rem_p := rail_deadline - clock()) <= 0 else _list_railway_deploys(list_argv, run=runner, timeout=min(15.0, rem_p), env=base_env)
                    if post_e or not post_d or post_d[0][0] != dep_id or post_d[0][1] != "SUCCESS" or post_d[0][3] != valid_commit: healthy, detail = False, post_e or f"post-readyz Railway deployment drift (latest={post_d[0][0] if post_d else None!r}, expected={dep_id!r})"  # noqa: E701
                _record({"step": step_name, "ok": healthy, "status": "ok" if healthy else "failed", **meta, **({"deployment_id": dep_id, "deployment_polls": dep_polls} if dep_id else {}), "readyz_attempts": attempts, "version_verified": ver_ok, "detail": detail, **({} if healthy else {"error": detail})})
            elif deploy_ok: _record({"step": step_name, "ok": True, "status": "ok", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls})  # noqa: E701
    def _check_worker_auth_idle(host: str, *, cmds: list[list[str]] | None = None) -> bool:
        p_argv = _worker_cmd(host, ["worker", "service", "status", "--check-control-plane", "--control-plane-url", str(verify_url), "--json"], local_prefix=(host_prefixes.get(host, local_prefix) if host == "local" else local_prefix), connect_timeout=connect_timeout, remote_prefix=(host_prefixes.get(host, ["code-mower"]) if host != "local" else ("code-mower",)))
        if cmds is not None: cmds.append(p_argv)  # noqa: E701
        p_proc, p_err = _exec_cmd(p_argv, run=(run if host == "local" else runner), timeout=min(15.0, step_timeout), env=(local_env if host == "local" else base_env), kill_pg=(host == "local"))
        p_pay, p_cp, p_ws = (pp0 := _parse_json_dict(p_proc.stdout) if (p_err is None and p_proc is not None) else None), (cp0 := pp0.get("control_plane") if (isinstance(pp0, Mapping) and isinstance(pp0.get("control_plane"), Mapping)) else None), (cp0.get("worker_status") if (cp0 is not None and isinstance(cp0.get("worker_status"), Mapping)) else None)
        p_base_ok, p_ver_ok = (p_err is None and p_proc is not None and p_proc.returncode == 0 and isinstance(p_pay, Mapping) and p_pay.get("ok") is True and p_pay.get("action") == "service.status" and p_pay.get("healthy") is True and p_pay.get("loaded") is True and p_pay.get("running") is True and not p_pay.get("issues") and p_cp is not None and p_cp.get("ok") is True and p_ws is not None and p_ws.get("ok") is True), ((readyz_ver is None) or (isinstance(p_cp_ver := ((p_rz.get("version") if isinstance(p_rz := p_cp.get("readyz"), Mapping) else None) if p_cp is not None else None), str) and bool(p_cp_ver.strip()) and _vers_match(p_cp_ver, readyz_ver)) or (skip_version_check and p_cp_ver is None))
        p_reg_ok, p_idle_ok = (p_ws is not None and p_ws.get("worker_online") is True and (not pre_lanes.get(host) or (isinstance(p_wl := p_ws.get("worker_lanes"), list) and {x.strip() for x in p_wl if isinstance(x, str) and x.strip()} == set(pre_lanes[host])))), (p_ws is not None and type(p_jobs := p_ws.get("worker_active_jobs")) is int and p_jobs == 0)
        return True if (p_base_ok and p_ver_ok and p_reg_ok and p_idle_ok) else _record({"step": f"worker:{host}", "host": host, "ok": False, "status": "failed", "commands": (cmds if cmds is not None else [*([pre_status_cmds[host]] if host in pre_status_cmds else []), p_argv]), **({"exit_code": p_proc.returncode} if p_proc is not None else {}), "error": _redact((f"control plane version {p_cp_ver!r} != {readyz_ver!r} during worker ({host}) auth preflight" if not p_ver_ok else (f"worker ({host}) is not registered online with expected lanes on {verify_url}" if not p_reg_ok else f"worker ({host}) has {p_jobs!r} active audit job(s); wait for active jobs to finish before upgrading")) if p_base_ok else str((p_ws or {}).get("detail") or (p_cp or {}).get("error") or (p_pay or {}).get("error") or _proc_err(p_proc, p_err, f"worker auth preflight ({host})")))})
    if failed_step is None and apply and valid_hosts and verify_url is not None and any(not _check_worker_auth_idle(h) for h in valid_hosts): pass  # noqa: E701
    if failed_step is None and local_cli and not cli_before_cp: _run_local_cli()  # noqa: E701
    for host in valid_hosts:
        if failed_step is not None: break  # noqa: E701
        st_sub, st_v_sub, upd_sub, step_name = ["worker", "service", "status", "--json"], ["worker", "service", "status", *(["--check-control-plane", "--control-plane-url", plan_cp_url] if plan_cp_url is not None else []), "--json"], ["worker", "self-update", "--apply", *(["--version", valid_ver] if valid_ver else []), "--json"], f"worker:{host}"
        w_env, w_prefix, r_prefix = (local_env if host == "local" else base_env), list(host_prefixes.get(host, local_prefix)), list(host_prefixes.get(host, ["code-mower"]) if host != "local" else ["code-mower"])
        w_timeout = explicit_timeout if explicit_timeout is not None else (runners.REMOTE_UPGRADE_SSH_TIMEOUT if host != "local" else DEFAULT_STEP_TIMEOUT)
        if not apply:
            dry_subs = [st_sub, *([st_v_sub] if plan_cp_url is not None else []), upd_sub, ["worker", "smoke", "--timeout", f"{round(min(runners.MAX_SMOKE_TIMEOUT, max(0.1, (w_timeout - min(5.0, w_timeout * 0.2)) / len(worker_service.DEFAULT_LANES))), 3):g}", "--json"], st_v_sub]
            _record({"step": step_name, "host": host, "ok": True, "status": "dry_run", "commands": [_worker_cmd(host, s, local_prefix=w_prefix, connect_timeout=connect_timeout) for s in dry_subs], **({"shared_cli_note": "if local worker shares the active CLI environment, --apply refuses to upgrade until the worker is stopped or installed in a dedicated venv"} if host == "local" else {})}); continue  # noqa: E702
        w_deadline, cmds, host_lanes = clock() + w_timeout, ([pre_status_cmds[host]] if host in pre_status_cmds else []), pre_lanes.get(host, ())
        if verify_url is not None and not _check_worker_auth_idle(host, cmds=cmds): break  # noqa: E701
        for action, lbl, sub in (("self-update", f"worker self-update ({host})", upd_sub), ("smoke", f"worker smoke ({host})", None)):
            if (w_rem := w_deadline - clock()) <= 0: _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, "error": f"{lbl} timed out after {w_timeout:g}s"}); break  # noqa: E701, E702
            argv = _worker_cmd(host, ["worker", "smoke", "--timeout", f"{round(min(runners.MAX_SMOKE_TIMEOUT, max(0.1, (w_rem - min(5.0, w_rem * 0.2)) / max(1, len(host_lanes) or len(worker_service.DEFAULT_LANES)))), 3):g}", "--json"] if sub is None else sub, local_prefix=w_prefix, connect_timeout=connect_timeout, remote_prefix=r_prefix)
            cmds.append(argv)
            ok_w, rc_w, err_w, w_pay = _run_worker_json(argv, action=action, expected_version=valid_ver, expected_url=verify_url, expected_lanes=host_lanes, verify_running=False, label=lbl, run=(run if host == "local" else runner), timeout=(max(w_rem, self_update.INSTALLER_TIMEOUT + 60.0) if action == "self-update" else w_rem), env=w_env, kill_pg=(host == "local" and action != "self-update"))
            if not ok_w:
                if action == "self-update" and rc_w is None and "timed out" in (err_w or ""): _exec_cmd(_worker_cmd(host, ["worker", "service", "restart", "--json"], local_prefix=w_prefix, connect_timeout=connect_timeout, remote_prefix=r_prefix), run=(run if host == "local" else runner), timeout=30.0, env=w_env)  # noqa: E701
                _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, **({"exit_code": rc_w} if rc_w is not None else {}), "error": err_w}); break  # noqa: E702
            if action == "self-update":
                if ls := _extract_lanes(w_pay): host_lanes = tuple(dict.fromkeys((*host_lanes, *ls)))  # noqa: E701
                if (dp := _extract_daemon_py(w_pay) or pre_py.get(host)) is not None: (w_prefix if host == "local" else r_prefix)[:] = [dp, "-P", "-m", "code_mower.cli"]  # noqa: E701
        else:
            v_argv, v_deadline, base_seen, v_err, v_rc = _worker_cmd(host, st_v_sub, local_prefix=w_prefix, connect_timeout=connect_timeout, remote_prefix=r_prefix), (w_deadline if verify_url is None else min(w_deadline, clock() + readyz_timeout)), None, f"worker service verify ({host}) timed out", None
            while (v_rem := v_deadline - clock()) > 0:
                cmds.append(v_argv)
                ok_v, v_rc, err_v, v_pay = _run_worker_json(v_argv, action="service.status", expected_version=valid_ver, expected_url=verify_url, expected_lanes=host_lanes, verify_running=True, label=f"worker service verify ({host})", run=(run if host == "local" else runner), timeout=v_rem, env=w_env, kill_pg=(host == "local"))
                if clock() > v_deadline: v_err = f"worker service verify ({host}) timed out"; break  # noqa: E701, E702
                if not ok_v:
                    v_err = err_v
                    if any(k in (err_v or "") for k in ("version mismatch", "control_plane_url", "unusable worker", "supervised launchctl", "dropped configured lane")): break  # noqa: E701
                elif verify_url is None: v_err = None; break  # noqa: E701, E702
                elif (wid := str((v_pay or {}).get("worker_id") or "").strip()) in seen_wids: v_err = f"duplicate worker_id {wid!r} across upgraded hosts"; break  # noqa: E701, E702
                else:
                    ws = cp.get("worker_status") if (isinstance(cp := (v_pay or {}).get("control_plane"), Mapping) and isinstance(cp.get("worker_status"), Mapping)) else None
                    ts = float(raw_ts) if (ws is not None and isinstance(raw_ts := ws.get("worker_seen"), (int, float)) and not isinstance(raw_ts, bool)) else None
                    if not isinstance(cp, Mapping) or cp.get("ok") is not True or ws is None or ws.get("ok") is not True: v_err = str((ws or {}).get("detail") or (cp.get("error") if isinstance(cp, Mapping) else None) or f"worker ({host}) failed authenticated /worker/status check")  # noqa: E701
                    else:
                        cp_ver_ok = (readyz_ver is None) or (isinstance(cp_ver := (rz.get("version") if isinstance(rz := cp.get("readyz"), Mapping) else None), str) and bool(cp_ver.strip()) and _vers_match(cp_ver, readyz_ver)) or (skip_version_check and cp_ver is None)
                        base_seen, exp_l, hb_l = ((wid, ts if ts is not None else -1.0) if (base_seen is None or base_seen[0] != wid) else base_seen), set(_extract_lanes(v_pay) or host_lanes), ({x.strip() for x in raw_hl if isinstance(x, str) and x.strip()} if isinstance(raw_hl := ws.get("worker_lanes"), list) else set())
                        if cp_ver_ok and ws.get("worker_online") is True and (valid_ver is None or _vers_match(ws.get("worker_version"), valid_ver)) and (not exp_l or hb_l == exp_l) and ts is not None and ts > base_seen[1]: seen_wids.add(wid); v_err = None; break  # noqa: E701, E702
                        v_err = f"control plane version {cp_ver!r} != {readyz_ver!r} during worker ({host}) verification" if not cp_ver_ok else f"worker ({host}) missing fresh authenticated post-restart check-in at {valid_ver!r}"
                if (v_rem := v_deadline - clock()) <= 0 or (valid_poll > 0 and v_rem <= valid_poll): break  # noqa: E701
                sleeper(min(valid_poll, v_rem))
            _record({"step": step_name, "host": host, "ok": v_err is None, "status": "ok" if v_err is None else "failed", "commands": cmds, **({"exit_code": v_rc} if v_err is not None and v_rc is not None else {}), **({"error": v_err} if v_err is not None else {"self_update_ok": True, "smoke_ok": True, **({"checkin_ok": True} if verify_url is not None else {})})})
    ok, next_step = failed_step is None and all(bool(s.get("ok")) for s in steps), shlex.join(["code-mower", "doctor", "--fleet", *(["--target-version", valid_ver] if valid_ver else []), *(["--cloud-gate-url", verify_url] if verify_url else [])])
    return {"schema_version": SCHEMA_VERSION, "mode": "apply" if apply else "dry_run", "ok": ok, "status": ("ok" if apply else "dry_run") if ok else "failed", "version": valid_ver, "failed_step": failed_step, "next_step": next_step, "steps": steps}
def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    mode, lines = str(report.get("mode") or "dry_run"), [f"Code Mower fleet upgrade ({report.get('mode') or 'dry_run'}, version={report.get('version') or 'latest'}): {report.get('status')}"]
    for step in (s for s in (report.get("steps") or ()) if isinstance(s, Mapping)):
        lines.extend([f"  [{str(step.get('status', 'unknown')).upper()}] {step.get('step')}", *(f"    cmd: {shlex.join(str(a) for a in cmd)}" for cmd in ([step["command"]] if isinstance(step.get("command"), list) else []) + [c for c in (step.get("commands") or ()) if isinstance(c, list)]), *(f"    {pfx}: {step[k]}" for k, pfx in (("readyz_url", "readyz"), ("shared_cli_note", "note"), ("error", "error")) if step.get(k))])
    if report.get("ok"): lines.append("Next: rerun with --apply to execute these steps." if mode == "dry_run" else f"Next: run `{report.get('next_step') or 'code-mower doctor --fleet'}` to verify fleet health.")  # noqa: E701
    return "\n".join(lines) + "\n"
