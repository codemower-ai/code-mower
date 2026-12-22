"""Day-2 fleet upgrade orchestrator for `code-mower upgrade --fleet`."""

from __future__ import annotations

import json, math, os, re, shlex, shutil, subprocess, time  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib import request as url_request

from . import doctor_fleet, runners, self_update, worker, worker_service
from .audit_progress import redact_detail

SCHEMA_VERSION = "code_mower.fleetUpgrade.v1"
CLOUD_GATE_HEALTH_SCHEMA = doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA
DEFAULT_READYZ_TIMEOUT, DEFAULT_STEP_TIMEOUT, MAX_TIMEOUT, DEFAULT_POLL_INTERVAL = 120.0, self_update.INSTALLER_TIMEOUT, 1200.0, 2.0
_RAILWAY_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_RAILWAY_FAIL_STATES = frozenset({"FAILED", "CRASHED", "CANCELED", "CANCELLED", "REMOVED"})
RunFn = Callable[..., subprocess.CompletedProcess[str]]
HttpProbeFn = Callable[[str, float], tuple[int | None, str, str | None]]
WhichFn = Callable[[str], str | None]
SelfUpdateFn = Callable[..., dict[str, Any]]


class FleetUpgradeError(ValueError):
    """Raised when fleet upgrade inputs are invalid."""


def _bad_str(raw: object) -> bool:
    return not isinstance(raw, str) or not raw or raw.startswith("-") or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw)


def _validate_version(raw: str | None) -> str | None:
    if raw is None: return None  # noqa: E701
    if _bad_str(raw): raise FleetUpgradeError(f"invalid --version: {raw!r}")  # noqa: E701
    cleaned = raw[1:] if raw.startswith(("v", "V")) and len(raw) > 1 and raw[1].isdigit() else raw
    try: return self_update.validate_version(cleaned)  # noqa: E701
    except ValueError as exc: raise FleetUpgradeError(f"invalid --version: {raw!r}") from exc  # noqa: E701


def _validate_railway_name(raw: str | None, flag: str) -> str | None:
    if raw is not None and (not isinstance(raw, str) or not _RAILWAY_NAME_RE.fullmatch(raw)):
        raise FleetUpgradeError(f"invalid {flag}: must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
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
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or (raw < 0 if allow_zero else raw <= 0) or raw > MAX_TIMEOUT:
        raise FleetUpgradeError(f"{label} must be between 0 and {MAX_TIMEOUT:g} seconds")
    return float(raw)


def _redact(raw: str) -> str:
    return redact_detail(raw)[:200]


def _proc_err(proc: subprocess.CompletedProcess[str] | None, err: str | None, label: str) -> str:
    if err: return err  # noqa: E701
    if proc is None: return f"{label} failed"  # noqa: E701
    raw = (proc.stderr or proc.stdout or "").strip()
    return f"{label} failed (exit {proc.returncode})" + (f": {_redact(raw.splitlines()[-1].strip())}" if raw else "")


def _exec_cmd(argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try: return run(list(argv), shell=False, capture_output=True, text=True, check=False, timeout=timeout, stdin=subprocess.DEVNULL, **({"env": dict(env)} if env is not None else {})), None  # noqa: E701
    except subprocess.TimeoutExpired: return None, f"{argv[0]} timed out after {timeout:g}s"  # noqa: E701
    except (OSError, subprocess.SubprocessError) as exc: return None, f"{argv[0]} failed: {exc.__class__.__name__}"  # noqa: E701


def _parse_json(raw: str | None) -> Any:
    if not raw or not raw.strip(): return None  # noqa: E701
    try: return json.loads(raw)  # noqa: E701
    except (ValueError, RecursionError): return None  # noqa: E701


def _parse_json_dict(raw: str | None) -> dict[str, Any] | None:
    parsed = _parse_json(raw)
    return parsed if isinstance(parsed, dict) else None


def _vers_match(reported: object, expected: str) -> bool:
    if not isinstance(reported, str) or not reported.strip(): return False  # noqa: E701
    try: return self_update._parse_version(reported.strip().lstrip("vV")) == self_update._parse_version(expected)  # noqa: E701
    except ValueError: return False  # noqa: E701


def _latest_railway_deploy(list_argv: Sequence[str], *, run: RunFn, timeout: float, env: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    proc, err = _exec_cmd(list_argv, run=run, timeout=timeout, env=env)
    if err or proc is None or proc.returncode != 0: return None, None, _proc_err(proc, err, "railway deployment list")  # noqa: E701
    parsed = _parse_json(proc.stdout)
    items = parsed if isinstance(parsed, list) else (parsed.get("deployments") if isinstance(parsed, dict) and isinstance(parsed.get("deployments"), list) else None)
    if not items or not isinstance(items[0], Mapping): return None, None, "railway deployment list returned no deployment entries"  # noqa: E701
    dep_id, status = items[0].get("id"), items[0].get("status")
    if not isinstance(dep_id, str) or not dep_id.strip() or not isinstance(status, str) or not status.strip():
        return None, None, "railway deployment list returned malformed deployment entry"
    return dep_id.strip(), status.strip().upper(), None


def _wait_railway_deploy(list_argv: Sequence[str], *, prior_id: str, expected_id: str | None, deadline: float, poll_interval: float, run: RunFn, env: Mapping[str, str], monotonic: Callable[[], float], sleep: Callable[[float], None]) -> tuple[bool, str | None, int, str]:
    attempts, reason = 0, "no deployment observed"
    while True:
        if (rem := deadline - monotonic()) <= 0: return False, None, attempts, f"Railway deployment did not reach SUCCESS after {attempts} poll(s): {reason}"  # noqa: E701
        attempts += 1
        dep_id, status, err = _latest_railway_deploy(list_argv, run=run, timeout=min(30.0, rem), env=env)
        if err is None and dep_id is not None and status is not None:
            if (expected_id is not None and dep_id != expected_id) or dep_id == prior_id: reason = f"waiting for new deployment (latest={dep_id})"  # noqa: E701
            elif status == "SUCCESS": return True, dep_id, attempts, f"deployment {dep_id} reached SUCCESS"  # noqa: E701
            elif status in _RAILWAY_FAIL_STATES: return False, dep_id, attempts, f"deployment {dep_id} ended in {status}"  # noqa: E701
            else: reason = f"deployment {dep_id} status={status}"  # noqa: E701
        else: reason = err or "railway deployment list failed"  # noqa: E701
        if (rem := deadline - monotonic()) <= 0: return False, dep_id, attempts, f"Railway deployment did not reach SUCCESS after {attempts} poll(s): {reason}"  # noqa: E701
        sleep(min(poll_interval, rem))


def _poll_readyz(readyz_url: str, *, expected_version: str | None, deadline: float, poll_interval: float, http_probe: HttpProbeFn, monotonic: Callable[[], float], sleep: Callable[[float], None]) -> tuple[bool, int, str, bool]:
    attempts, reason = 0, "no response"
    while True:
        if (rem := deadline - monotonic()) <= 0: return False, attempts, f"/readyz unhealthy after {attempts} attempt(s): {reason}", False  # noqa: E701
        attempts += 1
        code, body, err = http_probe(readyz_url, min(10.0, rem))
        parsed = _parse_json_dict(body) if (err is None and code == 200) else None
        schema_ok = parsed is not None and parsed.get("schema") == CLOUD_GATE_HEALTH_SCHEMA
        health = str(parsed.get("status") or "").strip().lower() if schema_ok and parsed is not None else None
        owner_act = bool(parsed.get("owner_action")) if schema_ok and parsed is not None else False
        rep_ver = parsed.get("version") if (schema_ok and parsed is not None and isinstance(parsed.get("version"), str) and parsed.get("version").strip()) else None
        ver_mismatch = expected_version is not None and rep_ver is not None and not _vers_match(rep_ver, expected_version)
        if err is None and code == 200 and schema_ok and health == "ok" and not owner_act and not ver_mismatch:
            return True, attempts, "/readyz healthy (HTTP 200)", bool(expected_version and rep_ver is not None)
        reason = err or (f"HTTP {code}" if code != 200 else ("invalid Cloud Gate health payload" if not schema_ok else ("owner_action required" if owner_act else (f"version={rep_ver!r} != {expected_version!r}" if ver_mismatch else f"status={health or 'unknown'}"))))
        if (rem := deadline - monotonic()) <= 0: return False, attempts, f"/readyz unhealthy after {attempts} attempt(s): {reason}", False  # noqa: E701
        sleep(min(poll_interval, rem))


def _worker_cmd(host: str, remote_argv: Sequence[str], *, connect_timeout: int) -> list[str]:
    return list(remote_argv) if host == "local" else ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}", "--", host, runners._build_remote_ssh_command(remote_argv)]


def _extract_doctor_failed_count(payload: Mapping[str, Any]) -> int | None:
    summary = payload.get("summary")
    for src in ((summary, payload) if isinstance(summary, Mapping) else (payload,)):
        for key in ("failures", "failed"):
            if type(val := src.get(key)) is int and val >= 0: return val  # noqa: E701
    return None


def _run_worker_json(argv: Sequence[str], *, action: str, expected_version: str | None, label: str, run: RunFn, timeout: float, env: Mapping[str, str]) -> tuple[bool, int | None, str | None]:
    proc, err = _exec_cmd(argv, run=run, timeout=timeout, env=env)
    if err is not None or proc is None: return False, None, _proc_err(proc, err, label)  # noqa: E701
    payload = _parse_json_dict(proc.stdout)
    if proc.returncode != 0 or payload is None or payload.get("ok") is not True:
        return False, proc.returncode, _redact(str(payload["error"])) if (payload and payload.get("error")) else _proc_err(proc, None, label)
    if payload.get("action") != action or (payload.get("schema_version") is not None and payload.get("schema_version") != worker_service.SCHEMA_VERSION):
        return False, proc.returncode, f"{label} returned unexpected payload shape"
    if action == "self-update" and expected_version is not None and not _vers_match(payload.get("after_version"), expected_version):
        return False, proc.returncode, f"{label} version mismatch (got {payload.get('after_version')!r}, expected {expected_version!r})"
    if action == "smoke":
        chks = payload.get("checks")
        if not isinstance(chks, list) or not chks or not all(isinstance(c, Mapping) and c.get("ok") is True for c in chks):
            return False, proc.returncode, f"{label} reported incomplete or failing smoke checks"
    return True, 0, None


def run_fleet_upgrade(*, version: str | None = None, local_cli: bool = True, railway_service: str | None = None, railway_env: str | None = None, control_plane_url: str | None = None, worker_hosts: Sequence[str] | None = None, skip_doctor: bool = False, apply: bool = False, timeout: float | None = None, poll_interval: float = DEFAULT_POLL_INTERVAL, run: RunFn | None = None, http_probe: HttpProbeFn | None = None, which: WhichFn | None = None, self_update_fn: SelfUpdateFn | None = None, env: Mapping[str, str] | None = None, monotonic: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    valid_ver = _validate_version(version)
    valid_svc, valid_env = _validate_railway_name(railway_service, "--railway-service"), _validate_railway_name(railway_env, "--railway-env")
    if valid_env is not None and valid_svc is None: raise FleetUpgradeError("--railway-env requires --railway-service")  # noqa: E701
    valid_url, valid_hosts = _validate_control_plane_url(control_plane_url), _validate_worker_hosts(worker_hosts)
    explicit_timeout, valid_poll = _validate_timeout(timeout), _validate_timeout(poll_interval, label="poll_interval", allow_zero=True)
    assert valid_poll is not None
    if not any((local_cli, valid_svc, valid_url, valid_hosts, not skip_doctor)): raise FleetUpgradeError("no fleet upgrade steps selected")  # noqa: E701
    step_timeout = explicit_timeout if explicit_timeout is not None else DEFAULT_STEP_TIMEOUT
    readyz_timeout = explicit_timeout if explicit_timeout is not None else DEFAULT_READYZ_TIMEOUT
    runner, probe = (subprocess.run if run is None else run), (doctor_fleet._default_http_probe if http_probe is None else http_probe)
    which_fn, upd_fn = (shutil.which if which is None else which), (self_update.run_self_update if self_update_fn is None else self_update_fn)
    base_env = os.environ if env is None else env
    clock, sleeper = (time.monotonic if monotonic is None else monotonic), (time.sleep if sleep is None else sleep)
    steps: list[dict[str, Any]] = []
    failed_step: str | None = None

    def _record(step: dict[str, Any]) -> bool:
        nonlocal failed_step
        steps.append(step)
        if not step.get("ok"):
            failed_step = str(step.get("step") or "unknown")
            return False
        return True

    if local_cli:
        env_ovr = {"UV_NO_CACHE": "1", "PIP_NO_CACHE_DIR": "1"}
        plan_argv = ["code-mower", "self-update", *(["--version", valid_ver] if valid_ver else []), "--skip-runner-venv", "--json"]
        if not apply: _record({"step": "local_cli", "ok": True, "status": "dry_run", "command": plan_argv, "env_overrides": env_ovr})  # noqa: E701
        else:
            cli_deadline = clock() + step_timeout

            def _bounded_cli_run(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
                if (rem := cli_deadline - clock()) <= 0: raise subprocess.TimeoutExpired(a[0] if a else "self-update", step_timeout)  # noqa: E701
                orig = kw.get("timeout")
                kw["timeout"] = min(float(orig), rem) if isinstance(orig, (int, float)) else rem
                return runner(*a, **kw)

            def _bounded_opener(req: Any, **kw: Any) -> Any:
                if (rem := cli_deadline - clock()) <= 0: raise TimeoutError(f"local CLI update timed out after {step_timeout:g}s")  # noqa: E701
                orig = kw.get("timeout")
                kw["timeout"] = min(float(orig), rem) if isinstance(orig, (int, float)) else rem
                return url_request.urlopen(req, **kw)

            try: upd = upd_fn(version=valid_ver, dry_run=False, skip_runner_venv=True, run=_bounded_cli_run, opener=_bounded_opener, which=which_fn, env={**base_env, **env_ovr})  # noqa: E701
            except (self_update.SelfUpdateError, ValueError, OSError, subprocess.SubprocessError) as exc:
                _record({"step": "local_cli", "ok": False, "status": "failed", "command": plan_argv, "error": _redact(str(exc))})
            else:
                ok_cli = bool(upd.get("ok"))
                cmd_used = upd.get("command") if isinstance(upd.get("command"), list) else plan_argv
                _record({"step": "local_cli", "ok": ok_cli, "status": str(upd.get("status") or ("ok" if ok_cli else "failed")), "command": cmd_used, **({"new_version": upd.get("new_version")} if upd.get("new_version") else {}), **({} if ok_cli else {"error": _redact(str(upd.get("error") or "local CLI self-update failed"))})})

    if failed_step is None and (valid_svc is not None or valid_url is not None):
        r_flags = ["--service", valid_svc, *(["--environment", valid_env] if valid_env else [])] if valid_svc else []
        redeploy_argv = ["railway", "redeploy", *r_flags, "--from-source", "-y", "--json"] if valid_svc else None
        list_argv = ["railway", "deployment", "list", *r_flags, "--limit", "1", "--json"] if valid_svc else None
        readyz_url, step_name = (f"{valid_url}/readyz" if valid_url else None), ("railway" if valid_svc else "control_plane")
        meta = {**({"command": redeploy_argv} if redeploy_argv else {}), **({"readyz_url": readyz_url} if readyz_url else {})}
        if not apply: _record({"step": step_name, "ok": True, "status": "dry_run", **meta})  # noqa: E701
        else:
            rail_deadline = clock() + (step_timeout if redeploy_argv is not None else readyz_timeout)
            deploy_ok, dep_id, dep_polls = True, None, 0
            if redeploy_argv is not None and list_argv is not None:
                rem0 = rail_deadline - clock()
                prior_id, _, prior_err = (None, None, "Railway timeout expired before baseline check") if rem0 <= 0 else _latest_railway_deploy(list_argv, run=runner, timeout=min(30.0, rem0), env=base_env)
                if prior_err or prior_id is None:
                    deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": f"unable to determine current Railway deployment baseline: {prior_err or 'missing deployment id'}"})
                elif (rem1 := rail_deadline - clock()) <= 0:
                    deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, "error": "Railway timeout expired before redeploy"})
                else:
                    proc, err = _exec_cmd(redeploy_argv, run=runner, timeout=rem1, env=base_env)
                    if err or proc is None or proc.returncode != 0:
                        deploy_ok = _record({"step": step_name, "ok": False, "status": "failed", **meta, **({"exit_code": proc.returncode} if proc else {}), "error": _proc_err(proc, err, "railway redeploy")})
                    else:
                        redep_json = _parse_json_dict(proc.stdout)
                        exp_id = str(v).strip() if (redep_json and isinstance((v := redep_json.get("id") or redep_json.get("deploymentId")), str) and v.strip()) else None
                        deploy_ok, dep_id, dep_polls, dep_detail = _wait_railway_deploy(list_argv, prior_id=prior_id, expected_id=exp_id, deadline=rail_deadline, poll_interval=valid_poll, run=runner, env=base_env, monotonic=clock, sleep=sleeper)
                        if not deploy_ok:
                            _record({"step": step_name, "ok": False, "status": "failed", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls, "error": dep_detail})
            if deploy_ok and readyz_url is not None:
                healthy, attempts, detail, ver_ok = _poll_readyz(readyz_url, expected_version=valid_ver, deadline=rail_deadline, poll_interval=valid_poll, http_probe=probe, monotonic=clock, sleep=sleeper)
                _record({"step": step_name, "ok": healthy, "status": "ok" if healthy else "failed", **meta, **({"deployment_id": dep_id, "deployment_polls": dep_polls} if dep_id else {}), "readyz_attempts": attempts, "version_verified": ver_ok, "detail": detail, **({} if healthy else {"error": detail})})
            elif deploy_ok: _record({"step": step_name, "ok": True, "status": "ok", **meta, "deployment_id": dep_id, "deployment_polls": dep_polls})  # noqa: E701

    connect_timeout = max(1, min(int(readyz_timeout), 10))
    for host in valid_hosts:
        if failed_step is not None: break  # noqa: E701
        upd_argv = _worker_cmd(host, ["code-mower", "worker", "self-update", "--apply", *(["--version", valid_ver] if valid_ver else []), "--json"], connect_timeout=connect_timeout)
        smk_argv = _worker_cmd(host, ["code-mower", "worker", "smoke", "--json"], connect_timeout=connect_timeout)
        step_name, cmds = f"worker:{host}", [upd_argv, smk_argv]
        w_timeout = explicit_timeout if explicit_timeout is not None else (runners.REMOTE_UPGRADE_SSH_TIMEOUT if host != "local" else DEFAULT_STEP_TIMEOUT)
        if not apply:
            _record({"step": step_name, "host": host, "ok": True, "status": "dry_run", "commands": cmds})
            continue
        w_deadline = clock() + w_timeout
        for action, lbl, argv in (("self-update", f"worker self-update ({host})", upd_argv), ("smoke", f"worker smoke ({host})", smk_argv)):
            if (w_rem := w_deadline - clock()) <= 0:
                _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, "error": f"{lbl} timed out after {w_timeout:g}s"})
                break
            ok_w, rc_w, err_w = _run_worker_json(argv, action=action, expected_version=valid_ver, label=lbl, run=runner, timeout=w_rem, env=base_env)
            if not ok_w:
                _record({"step": step_name, "host": host, "ok": False, "status": "failed", "commands": cmds, **({"exit_code": rc_w} if rc_w is not None else {}), "error": err_w})
                break
        else: _record({"step": step_name, "host": host, "ok": True, "status": "ok", "commands": cmds, "self_update_ok": True, "smoke_ok": True})  # noqa: E701

    if failed_step is None and not skip_doctor:
        doc_argv = ["code-mower", "doctor", "--fleet", "--json", *(["--target-version", valid_ver] if valid_ver else []), *(["--cloud-gate-url", valid_url] if valid_url else [])]
        if not apply: _record({"step": "doctor", "ok": True, "status": "dry_run", "command": doc_argv})  # noqa: E701
        else:
            proc, err = _exec_cmd(doc_argv, run=runner, timeout=step_timeout, env=base_env)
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
        for cmd in ([step["command"]] if isinstance(step.get("command"), list) else []) + [c for c in (step.get("commands") or ()) if isinstance(c, list)]:
            lines.append(f"    cmd: {shlex.join(str(a) for a in cmd)}")
        for k, pfx in (("readyz_url", "readyz"), ("error", "error")):
            if step.get(k): lines.append(f"    {pfx}: {step[k]}")  # noqa: E701
    if mode == "dry_run" and report.get("ok"): lines.append("Next: rerun with --apply to execute these steps.")  # noqa: E701
    return "\n".join(lines) + "\n"
