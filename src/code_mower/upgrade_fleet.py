"""Dry-run-first `code-mower upgrade --fleet` orchestrator (Issue #1458)."""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import error as urlerror, request as urlrequest

from . import __version__, doctor_fleet, runners, self_update, worker, worker_drain, worker_service, worker_upgrade

SCHEMA_VERSION = "code_mower.upgrade_fleet.v1"
DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS = 180.0
CLOUD_GATE_REMEDIATION = (
    "Cloud Gate builds from docker/gate.Dockerfile; deploy the target release via Railway "
    "GitHub auto-deploy or `railway up` from a clean release checkout, or pass --skip-cloud-gate."
)
HttpGetFn = Callable[[str, Mapping[str, str], float], tuple[int | None, bytes, str | None]]


def _resolve_scoped_gate_url(
    *, cloud_gate_url: str | None, cfg: Mapping[str, Any], fleet_config: Path | None,
    env_file: str | Path | None, env: Mapping[str, str], home: Path | None,
) -> str | None:
    if cloud_gate_url is not None:
        if not (raw := cloud_gate_url.strip()):
            raise ValueError("--cloud-gate-url must not be empty")
        return raw
    base_home = worker_service._home(home, env)
    candidates = (str(cfg.get("cloud_gate_url") or "").strip(),) if fleet_config is not None else (str(env.get("CODE_MOWER_CLOUD_GATE_URL") or "").strip(), str(cfg.get("cloud_gate_url") or "").strip())
    for candidate in candidates:
        if candidate:
            return candidate
    target_env = worker_service._env_path(env_file, home=base_home)
    if env_file is not None or (fleet_config is None and os.path.lexists(target_env)):
        parsed = worker.load_worker_env(target_env, env=env, require_token=False)
        return str(parsed.get(worker.CONTROL_PLANE_URL_ENV_KEY) or parsed.get(worker_service.CLOUD_GATE_URL_ENV_KEY) or "").strip() or None
    return None


def _resolve_worker_connection(
    *, norm_gate_url: str | None, env_file: str | Path | None, ssh_host: str | None,
    explicit_gate: bool, allow_insecure_localhost: bool, env_token: str | None, env: Mapping[str, str], home: Path | None,
) -> tuple[str, str]:
    eff_allow = allow_insecure_localhost and ssh_host is None
    if env_file is None and env_token is not None and norm_gate_url is not None:
        return norm_gate_url, worker._validate_secret_token(env_token, worker.WORKER_TOKEN_ENV_KEY)
    if norm_gate_url is not None:
        target_env = worker_service._env_path(env_file, home=worker_service._home(home, env))
        if env_file is not None or os.path.lexists(target_env):
            parsed = worker.load_worker_env(target_env, env=env, require_token=True)
            declared = [
                worker_upgrade._validate_cp_url(raw_u, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
                for key in (worker.CONTROL_PLANE_URL_ENV_KEY, worker_service.CLOUD_GATE_URL_ENV_KEY)
                if (raw_u := str(parsed.get(key) or "").strip())
            ]
            if any(u != norm_gate_url for u in declared) or (env_file is None and explicit_gate and not declared):
                raise ValueError("worker env file does not match selected control-plane URL; pass matching --env-file or set CODE_MOWER_WORKER_TOKEN")
    cp_url, tok = worker_drain.resolve_drain_connection(control_plane_url=norm_gate_url, env_file=env_file, env=env, home=home, allow_insecure_localhost=eff_allow)
    return worker_upgrade._validate_cp_url(cp_url, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost), tok


def _venv_root(py_path: Path) -> Path | None:
    root = py_path.parent.parent
    return root.resolve() if (root / "pyvenv.cfg").is_file() else None


def _shared_local_worker_venv_error(*, home: Path | None, env: Mapping[str, str], cli_python: str | Path | None = None) -> str | None:
    plist_path = worker_service._plist_path(None, home=worker_service._home(home, env))
    if not os.path.lexists(plist_path):
        return None
    try:
        pl_dict = worker_service._load_owned_plist(plist_path, "inspect")
    except (worker_service.WorkerServiceError, OSError) as exc:
        return f"unable to inspect local worker LaunchAgent plist ({plist_path}) for shared-environment safety: {exc}; pass --skip-local or repair the plist"
    prog = pl_dict.get("ProgramArguments")
    if pl_dict.get("Program") is not None or not worker_service._is_worker_prog(prog):
        return f"local worker LaunchAgent plist ({plist_path}) has unrecognized ProgramArguments; pass --skip-local or repair the plist"
    daemon_py = Path(os.path.abspath(str(prog[0])))
    cli_py = Path(os.path.abspath(str(sys.executable if cli_python is None else cli_python)))
    d_venv, c_venv = _venv_root(daemon_py), _venv_root(cli_py)
    if (d_venv == c_venv) if (d_venv is not None or c_venv is not None) else (daemon_py.resolve() == cli_py.resolve()):
        return f"local CLI ({cli_py}) and local worker LaunchAgent ({daemon_py}) share the same Python environment; pass --skip-local to avoid mutating the running local worker environment without draining"
    return None


def _verify_cloud_gate_readyz(
    url: str, *, target_version: str, allow_insecure_localhost: bool, timeout_seconds: float,
    http_get: HttpGetFn | None, sleep: Callable[[float], Any], monotonic: Callable[[], float],
) -> dict[str, Any]:
    norm_url = worker_upgrade._validate_cp_url(url, ssh_host=None, allow_insecure_localhost=allow_insecure_localhost)
    valid_timeout = worker_drain._validate_timeout(timeout_seconds, "cloud_gate_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    target_parsed = self_update._parse_version(target_version)
    deadline, polls, last_err = float(monotonic()) + valid_timeout, 0, "Cloud Gate /readyz did not converge"

    def _default_get(u: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
        now_req = float(monotonic())
        if (rem_req := deadline - now_req) <= 0:
            return None, b"", "cloud_gate_timeout exceeded"
        req_dl = min(deadline, now_req + timeout)
        req = urlrequest.Request(u, method="GET")
        for k, v in headers.items():
            req.add_header(k, v)
        opener = worker_drain._build_deadline_opener(req_dl, monotonic, disable_proxies=norm_url.lower().startswith("http://"))
        try:
            with opener.open(req, timeout=min(timeout, rem_req)) as resp:
                code_r = int(getattr(resp, "status", 200))
                body_r = worker_drain._read_response_body(resp, context="/readyz", deadline=req_dl, monotonic=monotonic)
        except urlerror.HTTPError as exc:
            code_r = int(exc.code)
            with suppress(Exception):
                exc.close()
            return code_r, b"", None
        except (worker.WorkerControlPlaneError, worker_drain.WorkerDrainError, urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            return getattr(exc, "status_code", None), b"", type(exc).__name__
        return code_r, body_r, None

    eff_get = _default_get if http_get is None else http_get
    while (rem := deadline - float(monotonic())) > 0:
        polls += 1
        code, raw, err = eff_get(f"{norm_url}/readyz", {"Accept": "application/json"}, min(15.0, rem))
        if float(monotonic()) > deadline:
            last_err = f"/readyz timed out waiting for v{target_version}"
            break
        if err is not None:
            last_err = f"/readyz unreachable ({err})"
        elif code != 200:
            last_err = f"/readyz returned HTTP {code}"
        else:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed = None
            if not isinstance(parsed, Mapping) or parsed.get("schema") != doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA:
                last_err = "/readyz returned invalid Cloud Gate health payload"
            elif str(parsed.get("status") or "").strip().lower() != "ok" or parsed.get("owner_action"):
                last_err = f"/readyz unhealthy (status={parsed.get('status') or 'unhealthy'})"
            elif not isinstance(obs := parsed.get("version"), str) or not obs.strip():
                last_err = "/readyz did not report a Cloud Gate version"
            else:
                try:
                    obs_norm = self_update.validate_version(obs.strip())
                except ValueError:
                    last_err = f"/readyz reported invalid version {obs.strip()[:64]!r}"
                else:
                    if self_update._parse_version(obs_norm) == target_parsed:
                        return {"step": "cloud_gate", "ok": True, "status": "verified", "mode": "verify_only", "url": norm_url, "version": obs_norm, "polls": polls}
                    last_err = f"/readyz is on v{obs_norm} (waiting for v{target_version})"
        if (rem_s := deadline - float(monotonic())) <= 0:
            break
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_s))
    return {"step": "cloud_gate", "ok": False, "status": "error", "mode": "verify_only", "url": norm_url, "target_version": target_version, "polls": polls, "error": last_err, "remediation": CLOUD_GATE_REMEDIATION}


def run_fleet_upgrade_orchestrator(
    *, apply: bool = False, version: str | None = None, fleet_config: Path | None = None,
    cloud_gate_url: str | None = None, cloud_gate_timeout: float = DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS,
    worker_host: str | None = None, worker_id: str = worker_drain.GLOBAL_DRAIN_TARGET,
    drain_timeout: float = worker_drain.DEFAULT_WAIT_TIMEOUT_SECONDS,
    settle_timeout: float = worker_upgrade.DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS,
    env_file: str | Path | None = None, allow_insecure_localhost: bool = False,
    skip_local: bool = False, skip_cloud_gate: bool = False, skip_worker: bool = False,
    skip_doctor: bool = False, skip_smoke: bool = False,
    fetch_version: Callable[[], str] | None = None, self_update_fn: Callable[..., dict[str, Any]] | None = None,
    http_get: HttpGetFn | None = None, worker_status_fn: Callable[..., dict[str, Any]] | None = None,
    worker_update_fn: Callable[..., dict[str, Any]] | None = None, drain_fn: Callable[..., dict[str, Any]] | None = None,
    resume_fn: Callable[..., dict[str, Any]] | None = None, status_fn: Callable[..., dict[str, Any]] | None = None,
    doctor_fn: Callable[..., doctor_fleet.FleetReport] | None = None, cli_python: str | Path | None = None,
    run: worker_upgrade.RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Orchestrate local CLI, Cloud Gate verification, drained worker upgrade, and fleet doctor."""
    eff_env = os.environ if env is None else env
    env_secrets = tuple(
        dict.fromkeys(
            v for v in (eff_env.get(worker.WORKER_TOKEN_ENV_KEY), os.environ.get(worker.WORKER_TOKEN_ENV_KEY))
            if isinstance(v, str) and v
        )
    )
    env_token = str(eff_env.get(worker.WORKER_TOKEN_ENV_KEY) or "").strip() or None
    eff_env_token = env_secrets[0] if env_secrets else None
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    runner = worker_upgrade._sanitized_runner(run, safe_env)
    explicit_ver = version is not None
    try:
        valid_ver = self_update.validate_version(version if version is not None else (fetch_version or self_update.fetch_pypi_version)())
        wid = worker_drain._validate_worker_id(worker_id)
        if not skip_worker and wid != worker_drain.GLOBAL_DRAIN_TARGET:
            raise ValueError(f"fleet worker upgrade requires global drain ('*'); targeted --worker-id {wid!r} is unsupported across worker restarts")
        valid_gate_timeout = worker_drain._validate_timeout(cloud_gate_timeout, "cloud_gate_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_drain_timeout = worker_drain._validate_timeout(drain_timeout, "drain_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_settle_timeout = worker_drain._validate_timeout(settle_timeout, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)

        cfg, cfg_err = doctor_fleet._load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
        if cfg_err is not None:
            raise ValueError(cfg_err.message)
        raw_host = worker_host if worker_host is not None else ((str(cfg.get("runners_host") or "").strip() or None) if fleet_config is not None else (str(eff_env.get("CODE_MOWER_FLEET_RUNNERS_HOST") or cfg.get("runners_host") or "").strip() or None))
        if worker_host is not None and (not isinstance(raw_host, str) or not raw_host.strip()):
            raise ValueError("--worker-host must not be empty")
        ssh_host = None if (raw_host is None or raw_host.strip() == "local") else runners.validate_host(raw_host.strip())
        host_label = ssh_host or "local"

        raw_gate_url = _resolve_scoped_gate_url(cloud_gate_url=cloud_gate_url, cfg=cfg, fleet_config=fleet_config, env_file=env_file, env=eff_env, home=home)
        if not skip_cloud_gate and raw_gate_url is None:
            raise ValueError("cloud_gate_url is required for Cloud Gate verification (set in fleet.json, pass --cloud-gate-url, or pass --skip-cloud-gate)")
        if not skip_worker and raw_gate_url is None and fleet_config is not None:
            raise ValueError("control-plane URL is required in selected --fleet-config for worker upgrade (pass --cloud-gate-url or --env-file)")
        norm_gate_url = worker_upgrade._validate_cp_url(raw_gate_url, ssh_host=(ssh_host if not skip_worker else None), allow_insecure_localhost=allow_insecure_localhost) if raw_gate_url is not None else None

        if not skip_local:
            if not explicit_ver and self_update._parse_version(__version__) > self_update._parse_version(valid_ver):
                raise ValueError(f"local CLI version {__version__} is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
            if (shared_err := _shared_local_worker_venv_error(home=home, env=eff_env, cli_python=cli_python)) is not None:
                raise ValueError(shared_err)

        resolved_cp_url, resolved_token = norm_gate_url, None
        if not skip_worker and apply:
            resolved_cp_url, resolved_token = _resolve_worker_connection(norm_gate_url=norm_gate_url, env_file=env_file, ssh_host=ssh_host, explicit_gate=(cloud_gate_url is not None or fleet_config is not None), allow_insecure_localhost=allow_insecure_localhost, env_token=env_token, env=eff_env, home=home)
    except (ValueError, worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, self_update.SelfUpdateError) as exc:
        raise type(exc)(worker_upgrade._scrub(str(exc), *env_secrets)) from None

    def _scrub_all(msg: str) -> str:
        return worker_upgrade._scrub(msg, resolved_token, *env_secrets)

    safe_host = _scrub_all(host_label)
    safe_gate_url = _scrub_all(norm_gate_url) if norm_gate_url is not None else None
    safe_cp_url = _scrub_all(resolved_cp_url) if resolved_cp_url is not None else None

    steps: list[dict[str, Any]] = []
    failed = False
    if skip_cloud_gate:
        steps.append({"step": "cloud_gate", "ok": True, "status": "skipped", "mode": "verify_only"})
    elif not apply:
        steps.append({"step": "cloud_gate", "ok": True, "status": "planned", "mode": "verify_only", "url": safe_gate_url, "target_version": valid_ver, "timeout_seconds": valid_gate_timeout})
    else:
        cg = _verify_cloud_gate_readyz(norm_gate_url or "", target_version=valid_ver, allow_insecure_localhost=allow_insecure_localhost, timeout_seconds=valid_gate_timeout, http_get=http_get, sleep=sleep, monotonic=monotonic)
        cg["url"] = _scrub_all(str(cg.get("url") or ""))
        if cg.get("error"):
            cg["error"] = _scrub_all(str(cg["error"]))
        steps.append(cg)
        failed = not cg["ok"]

    if not failed and not skip_worker and apply:
        _, pre_err = worker_upgrade.preflight_worker_host(
            ssh_host=ssh_host, cp_url=resolved_cp_url or "", token=resolved_token or "", worker_id=wid,
            target_version=valid_ver, explicit_version=explicit_ver, allow_insecure_localhost=allow_insecure_localhost,
            check_control_plane=True, env_token=eff_env_token, worker_status_fn=worker_status_fn, status_fn=status_fn,
            run=runner, env=safe_env, home=home, deadline=float(monotonic()) + valid_drain_timeout, monotonic=monotonic,
        )
        if pre_err is not None:
            steps.append({"step": "preflight", "ok": False, "status": "error", "error": _scrub_all(pre_err)})
            failed = True

    if skip_local:
        steps.append({"step": "local_cli", "ok": True, "status": "skipped"})
    elif failed:
        steps.append({"step": "local_cli", "ok": False, "status": "aborted"})
    else:
        try:
            live_cli_ver = None
            if apply and not explicit_ver and self_update_fn is None:
                live_cli_ver = self_update._verify_installed_version(self_update.detect_installation(), run=runner, env=safe_env)
                if live_cli_ver is not None and self_update._parse_version(live_cli_ver) > self_update._parse_version(valid_ver):
                    raise ValueError(f"local CLI version {live_cli_ver} is ahead of target {valid_ver}; pass --version {valid_ver} to pin")
            loc_kw: dict[str, Any] = {"version": valid_ver, "dry_run": not apply, "skip_runner_venv": True, "run": runner, "env": safe_env, "home": home}
            if self_update_fn is None and live_cli_ver is not None:
                loc_kw["current_version"] = live_cli_ver
            loc = (self_update_fn or self_update.run_self_update)(**loc_kw)
            loc_ok = isinstance(loc, Mapping) and loc.get("ok") is True
            loc_err = None if loc_ok else _scrub_all(str((loc.get("error") if isinstance(loc, Mapping) else None) or "local CLI upgrade failed"))
            loc_status = ("planned" if not apply else _scrub_all(str(loc.get("status") or "updated"))) if loc_ok else "error"
            steps.append({"step": "local_cli", "ok": loc_ok, "status": loc_status, "target_version": valid_ver, **({"error": loc_err} if loc_err else {})})
            failed = not loc_ok
        except Exception as exc:
            steps.append({"step": "local_cli", "ok": False, "status": "error", "error": _scrub_all(str(exc)) or type(exc).__name__})
            failed = True

    if skip_worker:
        steps.append({"step": "worker", "ok": True, "status": "skipped"})
    elif failed:
        steps.append({"step": "worker", "ok": False, "status": "aborted"})
    elif not apply:
        steps.append({"step": "worker", "ok": True, "status": "planned", "host": safe_host, "worker_id": wid, "control_plane_url": safe_cp_url, "actions": ["drain", "self-update", "resume", "verify-convergence"]})
    else:
        try:
            w_res = worker_upgrade.upgrade_worker_safely(cp_url=resolved_cp_url or "", token=resolved_token or "", target_version=valid_ver, explicit_version=explicit_ver, ssh_host=ssh_host, worker_id=wid, drain_timeout=valid_drain_timeout, settle_timeout=valid_settle_timeout, allow_insecure_localhost=allow_insecure_localhost, env_token=eff_env_token, worker_status_fn=worker_status_fn, worker_update_fn=worker_update_fn, drain_fn=drain_fn, resume_fn=resume_fn, status_fn=status_fn, run=runner, env=safe_env, home=home, sleep=sleep, monotonic=monotonic)
        except Exception as exc:
            w_res = {"step": "worker", "ok": False, "status": "error", "host": safe_host, "worker_id": wid, "control_plane_url": safe_cp_url, "error": _scrub_all(str(exc)) or type(exc).__name__}
        steps.append(w_res)
        failed = not w_res["ok"]

    doc_worker_host = host_label if (not skip_worker or worker_host is not None) else None
    safe_doc_worker_host = safe_host if (not skip_worker or worker_host is not None) else None
    if skip_doctor:
        steps.append({"step": "doctor", "ok": True, "status": "skipped"})
    elif failed:
        steps.append({"step": "doctor", "ok": False, "status": "aborted"})
    elif not apply:
        steps.append({"step": "doctor", "ok": True, "status": "planned", "worker_host": safe_doc_worker_host, "target_version": valid_ver})
    else:
        doc_env = {k: v for k, v in safe_env.items() if k not in {"CODE_MOWER_CLOUD_GATE_URL", "CODE_MOWER_FLEET_RUNNERS_HOST", "CODE_MOWER_FLEET_REPOS", "CODE_MOWER_GATE_APP_SLUG"}} if fleet_config is not None else safe_env
        try:
            rep = (doctor_fn or doctor_fleet.run_fleet_doctor)(fleet_config=fleet_config, cloud_gate_url=norm_gate_url, worker_host=doc_worker_host, target_version=valid_ver, skip_smoke=skip_smoke, env=doc_env, home=home)
            doc_ok = rep.failures == 0
            steps.append({"step": "doctor", "ok": doc_ok, "status": rep.status, "passed": rep.passed, "warnings": rep.warnings, "failures": rep.failures})
            failed = not doc_ok
        except Exception as exc:
            steps.append({"step": "doctor", "ok": False, "status": "error", "error": _scrub_all(str(exc)) or type(exc).__name__})
            failed = True

    return {"schema_version": SCHEMA_VERSION, "mode": "apply" if apply else "dry-run", "ok": not failed, "status": ("planned" if not apply else "upgraded") if not failed else "error", "target_version": valid_ver, "worker_host": safe_host, "cloud_gate_url": safe_gate_url or safe_cp_url, "steps": steps}


def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    lines = [f"Code Mower upgrade --fleet ({report.get('mode')})", f"Status: {report.get('status')} (target: v{report.get('target_version')}, worker_host: {report.get('worker_host')})", *([f"error: {report['error']}"] if report.get("error") else [])]
    for s in report.get("steps") or ():
        if isinstance(s, Mapping):
            err_txt = f" - {s['error']}" if s.get("error") else ""
            lines.append(f"- {s.get('step')}: {s.get('status')}{err_txt}")
            if s.get("remediation"):
                lines.append(f"  remediation: {s['remediation']}")
    return "\n".join(lines) + "\n"


def main_fleet_upgrade(args: Any) -> int:
    try:
        report = run_fleet_upgrade_orchestrator(
            apply=bool(args.apply), version=args.version, fleet_config=args.fleet_config, cloud_gate_url=args.cloud_gate_url,
            cloud_gate_timeout=DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS if args.cloud_gate_timeout is None else float(args.cloud_gate_timeout),
            worker_host=args.worker_host, worker_id=worker_drain.GLOBAL_DRAIN_TARGET if args.worker_id is None else args.worker_id,
            drain_timeout=worker_drain.DEFAULT_WAIT_TIMEOUT_SECONDS if args.drain_timeout is None else float(args.drain_timeout),
            settle_timeout=worker_upgrade.DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS if args.settle_timeout is None else float(args.settle_timeout),
            env_file=args.env_file, allow_insecure_localhost=bool(args.allow_insecure_localhost), skip_local=bool(args.skip_local),
            skip_cloud_gate=bool(args.skip_cloud_gate), skip_worker=bool(args.skip_worker), skip_doctor=bool(args.skip_doctor), skip_smoke=bool(args.skip_smoke),
        )
    except (ValueError, worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, self_update.SelfUpdateError) as exc:
        msg = worker_upgrade._scrub(str(exc), os.environ.get(worker.WORKER_TOKEN_ENV_KEY))
        print(json.dumps({"schema_version": SCHEMA_VERSION, "mode": "apply" if args.apply else "dry-run", "ok": False, "status": "error", "error": msg}, indent=2, sort_keys=True) if args.json else f"error: {msg}", file=sys.stdout if args.json else sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_fleet_upgrade_text(report), end="\n" if args.json else "")
    return 0 if report["ok"] else 1
