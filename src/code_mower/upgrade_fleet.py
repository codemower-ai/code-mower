"""Dry-run-first fleet upgrade orchestrator for `code-mower upgrade --fleet`."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import __version__, doctor_fleet, runners, self_update, upgrade, worker, worker_drain, worker_service

SCHEMA_VERSION = "code_mower.upgrade_fleet.v1"
DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS, DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS = 120.0, 150.0
EXIT_OK, EXIT_FAILED, EXIT_ERROR = 0, 1, 2
RunFn = Callable[..., subprocess.CompletedProcess[str]]
_CONFLICT_VALUE_FLAGS = (("--repo", "repo"), ("--config", "config"), ("--profile", "profile"), ("--pin", "pin"))
_CONFLICT_BOOL_FLAGS = (("--check", "check"), ("--to-zero-workflow", "to_zero_workflow"), ("--keep-local-cli-audits", "keep_local_cli_audits"), ("--pin-only", "pin_only"), ("--force", "force"), ("--sync-builder-identity", "sync_builder_identity"))


class UpgradeFleetError(ValueError):
    """Fail-closed validation or configuration error before fleet upgrade execution."""


def _scrub(msg: str, *secret_vals: str | None) -> str:
    return upgrade._sanitize_error_message(worker._redact_secret(msg, *secret_vals))


def _opt_cfg_str(cfg: Mapping[str, Any], key: str) -> str | None:
    if (raw := cfg.get(key)) is None:
        return None
    if not isinstance(raw, str):
        raise UpgradeFleetError(f"fleet.json field {key!r} must be a string")
    return raw.strip() or None


def _discover_gate_url_from_worker_env(env_file: str | Path | None, *, env: Mapping[str, str], home: Path | None, allow_insecure_localhost: bool, env_tok: str | None) -> str | None:
    try:
        base_home = worker_service._home(home, env)
        target_env = worker_service._env_path(env_file, home=base_home)
        parsed = worker.load_worker_env(target_env, env=env, require_token=False) if (env_file is not None or os.path.lexists(target_env)) else {}
        if url := worker_service._resolve_control_plane_url(None, existing_env=parsed, env=env, home=base_home, allow_insecure_localhost=allow_insecure_localhost):
            return worker_drain._validate_base_url(url, allow_insecure_localhost=allow_insecure_localhost)
    except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, ValueError, OSError) as exc:
        if env_file is not None:
            raise UpgradeFleetError(_scrub(str(exc), env_tok)) from None
    return None


def _summarize_doctor(report: Any) -> tuple[bool, dict[str, Any], list[dict[str, str]]]:
    data = report.as_dict() if hasattr(report, "as_dict") and callable(report.as_dict) else report
    if not isinstance(data, Mapping):
        raise ValueError("fleet doctor returned invalid report")
    raw_checks = data.get("checks") if isinstance(data.get("checks"), list) else []
    failed = [{"name": str(c.get("name") or "unknown"), "message": str(c.get("message") or "")} for c in raw_checks if isinstance(c, Mapping) and c.get("status") == doctor_fleet.STATUS_FAIL]
    summary = dict(data["summary"]) if isinstance(data.get("summary"), Mapping) else {"failures": len(failed)}
    failures = summary["failures"] if type(summary.get("failures")) is int else len(failed)
    return (failures == 0 and not failed and str(data.get("status") or "").lower() != doctor_fleet.STATUS_FAIL), summary, failed


def _shares_local_worker_venv(home: Path | None, env: Mapping[str, str], cli_exe: str | Path) -> bool:
    with suppress(OSError, worker_service.WorkerServiceError):
        plist = worker_service._plist_path(None, home=worker_service._home(home, env))
        if not os.path.lexists(plist):
            return False
        _, pl, err = runners._load_plist_checked(plist)
        if not err and isinstance(pl, Mapping) and pl.get("Label") == worker_service.LAUNCHAGENT_LABEL and worker_service._is_worker_prog(prog := pl.get("ProgramArguments")):
            return os.path.realpath(Path(prog[0]).parent.parent) == os.path.realpath(Path(cli_exe).parent.parent)
    return False


def _wait_worker_converged(status_fn: Callable[..., dict[str, Any]], cp_url: str, tok: str, *, wid: str, old_wid: str | None, expected_wid: str | None, target_version: str, allow_insecure_localhost: bool, timeout_seconds: float, sleep: Callable[[float], Any], monotonic: Callable[[], float]) -> bool:
    deadline = float(monotonic()) + max(0.0, timeout_seconds)
    def _ver_ok(w: Mapping[str, Any]) -> bool:
        return isinstance(v := w.get("version"), str) and (nv := doctor_fleet._norm_ver(v)) is not None and doctor_fleet._vers_equal(nv, target_version)
    while True:
        with suppress(worker_drain.WorkerDrainError, ValueError):
            st = status_fn(cp_url, tok, allow_insecure_localhost=allow_insecure_localhost)
            online = [w for w in (st.get("workers") or ()) if isinstance(w, Mapping) and w.get("stale") is False]
            target_id = expected_wid or (old_wid if wid == worker_drain.GLOBAL_DRAIN_TARGET else wid)
            has_target = (any(w.get("worker_id") == target_id and _ver_ok(w) for w in online) if target_id else any(_ver_ok(w) for w in online))
            old_outdated = bool(old_wid and old_wid != target_id and any(w.get("worker_id") == old_wid and not _ver_ok(w) for w in online))
            if has_target and not old_outdated:
                return True
        if (rem := deadline - float(monotonic())) <= 0:
            return False
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem))


def _step_cloud_gate(*, apply: bool, gate_url: str | None, target_version: str, allow_insecure_localhost: bool, timeout: float, readyz_get_fn: worker_service.HttpGetFn | None, sleep: Callable[[float], Any], monotonic: Callable[[], float]) -> dict[str, Any]:
    if gate_url is None:
        return {"step": "cloud_gate", "ok": True, "status": "skipped", "reason": "cloud_gate_url_unconfigured", "remediation": "pass --cloud-gate-url <url> or set cloud_gate_url in fleet.json to verify Cloud Gate version"}
    base: dict[str, Any] = {"step": "cloud_gate", "cloud_gate_url": gate_url, "target_version": target_version, "timeout_seconds": timeout}
    if not apply:
        return {**base, "ok": True, "status": "dry_run", "action": "verify_readyz"}
    deadline, last_detail = float(monotonic()) + timeout, "unverified"
    while True:
        rem = deadline - float(monotonic())
        try:
            rz = worker_service.verify_control_plane_pairing(gate_url, check_auth=False, allow_insecure_localhost=allow_insecure_localhost, timeout=min(worker.DEFAULT_HTTP_TIMEOUT_SECONDS, max(1.0, rem)), http_get=readyz_get_fn)["readyz"]
            rv = rz.get("version") if isinstance(rz, Mapping) else None
            nv = doctor_fleet._norm_ver(rv) if isinstance(rv, str) else None
            if isinstance(rz, Mapping) and rz.get("ok") is True and nv is not None and doctor_fleet._vers_equal(nv, target_version):
                return {**base, "ok": True, "status": "verified", "verified_version": nv}
            last_detail = f"version={nv or rv or 'unknown'}" if (isinstance(rz, Mapping) and rz.get("ok") is True) else str((rz or {}).get("detail") or "unhealthy")
        except (worker_service.WorkerServiceError, ValueError) as exc:
            last_detail = str(exc)
        if (rem_sleep := deadline - float(monotonic())) <= 0:
            remediation = f"Cloud Gate builds from docker/gate.Dockerfile; deploy v{target_version} via Railway GitHub auto-deploy or 'railway up' from a v{target_version} checkout, or pass --skip-cloud-gate for a worker-only upgrade."
            return {**base, "ok": False, "status": "error", "error": f"Cloud Gate /readyz did not reach v{target_version} within {timeout:g}s ({last_detail})", "remediation": remediation}
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_sleep))


def _precheck_worker(eff_w_status: Callable[..., dict[str, Any]], eff_status_fn: Callable[..., dict[str, Any]] | None, *, ssh_host: str | None, cp_url: str, tok: str, wid: str, target_version: str, explicit_version: bool, allow_insecure_localhost: bool, env_tok: str | None) -> tuple[str | None, str | None]:
    old_wid: str | None = None
    try:
        st_host = eff_w_status(host=ssh_host)
        if not isinstance(st_host, Mapping):
            raise ValueError("invalid worker service status payload")
        if st_host.get("control_plane_url_conflict"):
            return None, "worker host has conflicting control_plane_url between LaunchAgent plist and worker.env"
        if st_host.get("ok") is not True or st_host.get("healthy") is not True:
            issues = [str(i) for i in (st_host.get("issues") or ()) if isinstance(i, str) and i.strip()]
            return None, f"worker host unhealthy: {_scrub('; '.join(issues) or 'worker service is unhealthy', tok, env_tok)}"
        host_cp = worker_drain._validate_base_url(str(st_host.get("control_plane_url") or ""), allow_insecure_localhost=allow_insecure_localhost)
        if host_cp != cp_url:
            return None, f"control-plane mismatch: drain target {cp_url} != worker host {host_cp}"
        raw_wid = st_host.get("worker_id")
        old_wid = raw_wid.strip() if isinstance(raw_wid, str) and raw_wid.strip() else None
        if wid != worker_drain.GLOBAL_DRAIN_TARGET and old_wid != wid:
            return None, f"worker_id mismatch: --worker-id {wid!r} != target host ({old_wid or 'unknown'})"
        if not explicit_version and isinstance(hv := st_host.get("version"), str) and (nv := doctor_fleet._norm_ver(hv)) and self_update._parse_version(nv) > self_update._parse_version(target_version):
            return None, f"worker version {nv} is ahead of target {target_version}; pass --version {target_version} to pin"
    except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, ValueError, OSError) as exc:
        return None, f"worker_status: {_scrub(str(exc), tok, env_tok)}"
    if eff_status_fn is not None:
        try:
            pre_st = eff_status_fn(cp_url, tok, allow_insecure_localhost=allow_insecure_localhost)
            markers = worker_drain._drain_markers(pre_st.get("draining_workers")) if isinstance(pre_st, Mapping) else None
            if markers is None:
                return None, "drain: control-plane /worker/status returned invalid drain markers"
            if wid in markers or worker_drain.GLOBAL_DRAIN_TARGET in markers or bool(pre_st.get("global_draining")) or (wid == worker_drain.GLOBAL_DRAIN_TARGET and bool(markers)):
                return None, f"drain: refusing to start upgrade while drain is already active for {wid}"
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            return None, f"drain: {_scrub(str(exc), tok, env_tok)}"
    return old_wid, None


def run_fleet_upgrade_orchestrator(
    *, version: str | None = None, fleet_config: Path | None = None, cloud_gate_url: str | None = None,
    cloud_gate_timeout: float | None = None, worker_host: str | None = None, worker_id: str | None = None,
    drain_timeout: float | None = None, env_file: str | Path | None = None, allow_insecure_localhost: bool = False,
    apply: bool = False, skip_local: bool = False, skip_cloud_gate: bool = False, skip_worker: bool = False,
    skip_doctor: bool = False, worker_settle_timeout: float = DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS,
    fetch_version: Callable[[], str] | None = None, local_update_fn: Callable[..., dict[str, Any]] | None = None,
    run: RunFn | None = None, readyz_get_fn: worker_service.HttpGetFn | None = None,
    resolve_connection_fn: Callable[..., tuple[str, str]] | None = None, drain_fn: Callable[..., dict[str, Any]] | None = None,
    worker_update_fn: Callable[..., dict[str, Any]] | None = None, resume_fn: Callable[..., dict[str, Any]] | None = None,
    status_fn: Callable[..., dict[str, Any]] | None = None, worker_status_fn: Callable[..., dict[str, Any]] | None = None,
    doctor_fn: Callable[..., Any] | None = None, cli_executable: str | Path | None = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
    env: Mapping[str, str] | None = None, home: Path | None = None,
) -> dict[str, Any]:
    """Plan or apply a full fleet upgrade: CLI -> Cloud Gate verify -> drained worker -> fleet doctor."""
    eff_env, runner = (os.environ if env is None else env), (subprocess.run if run is None else run)
    env_tok, explicit_version = (str(eff_env.get(worker.WORKER_TOKEN_ENV_KEY, "")).strip() or None), (version is not None)
    cfg, cfg_err = doctor_fleet._load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    if cfg_err is not None:
        raise UpgradeFleetError(cfg_err.message)
    for fl, val in (("--cloud-gate-url", cloud_gate_url), ("--worker-host", worker_host)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise UpgradeFleetError(f"invalid {fl}: must be a non-empty string")
    try:
        env_repos_set = "CODE_MOWER_FLEET_REPOS" in eff_env
        eff_repos = doctor_fleet._parse_repo_list(str(eff_env.get("CODE_MOWER_FLEET_REPOS") or "").strip()) if env_repos_set else doctor_fleet._parse_repo_list(cfg.get("repos"))
        has_explicit_repos = env_repos_set or ("repos" in cfg)
        raw_gate = cloud_gate_url.strip() if cloud_gate_url is not None else (str(eff_env.get("CODE_MOWER_CLOUD_GATE_URL") or "").strip() or _opt_cfg_str(cfg, "cloud_gate_url"))
        eff_gate_url = worker_drain._validate_base_url(raw_gate, allow_insecure_localhost=allow_insecure_localhost) if raw_gate else None
        raw_host = worker_host.strip() if worker_host is not None else (str(eff_env.get("CODE_MOWER_FLEET_RUNNERS_HOST") or "").strip() or _opt_cfg_str(cfg, "runners_host"))
        ssh_host = None if (raw_host is None or raw_host == "local") else runners.validate_host(raw_host)
        wid = worker_drain._validate_worker_id(worker_drain.GLOBAL_DRAIN_TARGET if worker_id is None else worker_id)
        valid_drain_timeout = worker_drain._validate_timeout(worker_drain.DEFAULT_WAIT_TIMEOUT_SECONDS if drain_timeout is None else drain_timeout, "drain_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_gate_timeout = worker_drain._validate_timeout(DEFAULT_CLOUD_GATE_TIMEOUT_SECONDS if cloud_gate_timeout is None else cloud_gate_timeout, "cloud_gate_timeout", allow_zero=True, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        valid_settle_timeout = worker_drain._validate_timeout(worker_settle_timeout, "worker_settle_timeout", allow_zero=True, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
        target_version = self_update.validate_version(version if explicit_version else (fetch_version or self_update.fetch_pypi_version)())
        if not explicit_version and self_update._parse_version(target_version) < self_update._parse_version(__version__):
            raise UpgradeFleetError(f"resolved PyPI version {target_version} is older than installed CLI {__version__}; pass --version {target_version} to explicitly pin")
    except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, self_update.SelfUpdateError, runners.RunnerError, ValueError) as exc:
        raise UpgradeFleetError(_scrub(str(exc), env_tok)) from None

    safe_env, host_label, aborted, resolved_gate_url = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}, (ssh_host or "local"), False, eff_gate_url
    eff_status_fn = status_fn if status_fn is not None else (worker_drain.fetch_worker_status if drain_fn is None else None)
    eff_w_status = worker_status_fn or (lambda **kw: worker_service.run_worker_service_status(host=kw["host"], env_file=(env_file if ssh_host is None else None), run=runner, env=safe_env, home=home))
    cp_url, tok, old_wid, worker_pre_err = None, "", None, None
    if not skip_worker:
        try:
            cp_url, tok = (resolve_connection_fn or worker_drain.resolve_drain_connection)(control_plane_url=eff_gate_url, env_file=env_file, env=eff_env, home=home, allow_insecure_localhost=allow_insecure_localhost)
            cp_url, tok = worker_drain._validate_base_url(cp_url, allow_insecure_localhost=allow_insecure_localhost), worker._validate_secret_token(tok, worker.WORKER_TOKEN_ENV_KEY)
            resolved_gate_url = resolved_gate_url or cp_url
        except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, ValueError) as exc:
            worker_pre_err = _scrub(str(exc), tok, env_tok)
        else:
            if apply:
                old_wid, worker_pre_err = _precheck_worker(eff_w_status, eff_status_fn, ssh_host=ssh_host, cp_url=cp_url, tok=tok, wid=wid, target_version=target_version, explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, env_tok=env_tok)
    if resolved_gate_url is None:
        resolved_gate_url = _discover_gate_url_from_worker_env(env_file, env=eff_env, home=home, allow_insecure_localhost=allow_insecure_localhost, env_tok=env_tok)
    if apply and worker_pre_err is not None:
        aborted = True
    steps: list[dict[str, Any]] = [{"step": "discovery", "ok": True, "status": "resolved", "target_version": target_version, "repos": eff_repos, "cloud_gate_url": resolved_gate_url, "worker_host": host_label}]

    if skip_local or aborted:
        steps.append({"step": "local_cli", "ok": True, "status": "skipped", "reason": "--skip-local" if skip_local else "aborted after worker prerequisite failure"})
    elif _shares_local_worker_venv(home, eff_env, cli_executable or sys.executable):
        steps.append({"step": "local_cli", "ok": False, "status": "error", "error": "local CLI shares the active local worker interpreter; pass --skip-local so the worker step upgrades it under drain"})
        aborted = apply
    else:
        try:
            local_res = local_update_fn(version=target_version, apply=apply) if local_update_fn is not None else self_update.run_self_update(version=target_version, dry_run=not apply, skip_runner_venv=True, run=runner, env=safe_env, home=home)
            if not isinstance(local_res, Mapping) or local_res.get("ok") is not True:
                steps.append({"step": "local_cli", "ok": False, "status": "error", "error": _scrub(str((local_res or {}).get("error") or "local CLI upgrade failed"), env_tok)})
                aborted = apply
            else:
                steps.append({"step": "local_cli", "ok": True, "status": str(local_res.get("status") or ("dry_run" if not apply else "updated")), "target_version": target_version, **{k: local_res[k] for k in ("current_version", "new_version", "command") if k in local_res}})
        except (self_update.SelfUpdateError, ValueError, OSError) as exc:
            steps.append({"step": "local_cli", "ok": False, "status": "error", "error": _scrub(str(exc), env_tok)})
            aborted = apply

    if skip_cloud_gate or aborted:
        steps.append({"step": "cloud_gate", "ok": True, "status": "skipped", "reason": "--skip-cloud-gate" if skip_cloud_gate else "aborted after prior step failure"})
    else:
        g_step = _step_cloud_gate(apply=apply, gate_url=resolved_gate_url, target_version=target_version, allow_insecure_localhost=allow_insecure_localhost, timeout=valid_gate_timeout, readyz_get_fn=readyz_get_fn, sleep=sleep, monotonic=monotonic)
        steps.append(g_step)
        aborted = aborted or (apply and not g_step["ok"])

    if skip_worker:
        steps.append({"step": "worker", "ok": True, "status": "skipped", "reason": "--skip-worker"})
    elif worker_pre_err is not None:
        steps.append({"step": "worker", "ok": False, "status": "error", "host": host_label, "worker_id": wid, **({"control_plane_url": cp_url} if cp_url else {}), "error": worker_pre_err})
        aborted = apply
    elif aborted:
        steps.append({"step": "worker", "ok": True, "status": "skipped", "reason": "aborted after prior step failure"})
    else:
        assert cp_url is not None
        drain_reason = f"fleet upgrade to {target_version} [{secrets.token_hex(4)}]"
        if not apply:
            steps.append({"step": "worker", "ok": True, "status": "dry_run", "host": host_label, "worker_id": wid, "control_plane_url": cp_url, "planned_actions": [{"action": "drain", "worker_id": wid, "reason": drain_reason, "if_not_draining": True, "timeout_seconds": valid_drain_timeout}, {"action": "worker_self_update", "version": target_version, "host": host_label}, {"action": "resume", "worker_id": wid}]})
        else:
            eff_drain = drain_fn or worker_drain.drain_and_wait
            eff_resume = resume_fn or worker_drain.request_worker_resume
            eff_upd = worker_update_fn or (lambda **kw: worker_service.run_worker_self_update(version=kw["version"], host=kw["host"], env_file=(env_file if ssh_host is None else None), apply=True, run=runner, env=safe_env, home=home))
            drain_out, upd_out, resume_out, w_errors, drain_token, new_wid = None, None, None, [], None, None
            recheck_err: str | None = None
            if not skip_local or (not skip_cloud_gate and resolved_gate_url is not None):
                old_wid, recheck_err = _precheck_worker(eff_w_status, None, ssh_host=ssh_host, cp_url=cp_url, tok=tok, wid=wid, target_version=target_version, explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, env_tok=env_tok)
            if recheck_err is not None:
                w_errors.append(recheck_err)
            else:
                try:
                    def _record_tok(resp: Mapping[str, Any]) -> None:
                        nonlocal drain_token
                        if isinstance(dt := resp.get("drain_token"), str) and dt.strip():
                            drain_token = dt.strip()
                    try:
                        d_kw: dict[str, Any] = {"worker_id": wid, "reason": drain_reason, "requested_by": "fleet-upgrade", "if_not_draining": True, "wait": True, "timeout_seconds": valid_drain_timeout, "allow_insecure_localhost": allow_insecure_localhost}
                        if drain_fn is None:
                            d_kw.update({"on_acquired": _record_tok, "sleep": sleep, "monotonic": monotonic})
                        d_res = eff_drain(cp_url, tok, **d_kw)
                        if isinstance(d_res, Mapping):
                            _record_tok(d_res)
                        if not isinstance(d_res, Mapping) or d_res.get("ok") is not True or d_res.get("drained") is not True or drain_token is None or (d_res.get("reason") is not None and d_res.get("reason") != drain_reason):
                            raise worker_drain.WorkerDrainError("worker drain did not complete cleanly")
                        drain_out = {k: d_res[k] for k in ("ok", "worker_id", "draining", "drained", "in_flight_jobs", "waited", "polls", "elapsed_seconds") if k in d_res}
                    except worker_drain.WorkerDrainConflictError as exc:
                        w_errors.append(f"drain: {_scrub(str(exc), tok, env_tok)}")
                    except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                        if isinstance(et := getattr(exc, "drain_token", None), str) and et.strip():
                            drain_token = et.strip()
                        w_errors.append(f"drain: {_scrub(str(exc), tok, env_tok, drain_token)}")
                    if not w_errors and (wid != worker_drain.GLOBAL_DRAIN_TARGET or (isinstance(drain_out, Mapping) and drain_out.get("waited"))):
                        old_wid, post_drain_err = _precheck_worker(eff_w_status, None, ssh_host=ssh_host, cp_url=cp_url, tok=tok, wid=wid, target_version=target_version, explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, env_tok=env_tok)
                        if post_drain_err is not None:
                            w_errors.append(post_drain_err)
                    if not w_errors:
                        try:
                            u_res = eff_upd(version=target_version, host=ssh_host, apply=True)
                            if not isinstance(u_res, Mapping) or u_res.get("ok") is not True:
                                u_err = _scrub(str((u_res or {}).get("error") or "worker self-update failed"), tok, env_tok, drain_token)
                                upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                            else:
                                upd_out = {k: u_res[k] for k in ("ok", "status", "host", "before_version", "after_version") if k in u_res}
                                if isinstance(svc := u_res.get("service"), Mapping) and isinstance(sw := svc.get("worker_id"), str) and sw.strip():
                                    new_wid = sw.strip()
                        except (worker_service.WorkerServiceError, ValueError, OSError) as exc:
                            u_err = _scrub(str(exc), tok, env_tok, drain_token)
                            upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                finally:
                    if drain_token is not None:
                        try:
                            r_res = eff_resume(cp_url, tok, worker_id=wid, expected_drain_token=drain_token, expected_reason=drain_reason, expected_requested_by="fleet-upgrade", allow_insecure_localhost=allow_insecure_localhost)
                            if not isinstance(r_res, Mapping) or r_res.get("ok") is not True or r_res.get("draining") is not False:
                                r_msg = "worker is still draining after resume" if (isinstance(r_res, Mapping) and r_res.get("ok") is True and r_res.get("draining") is True) else "control-plane returned invalid resume response"
                                resume_out, w_errors = {"ok": False, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                            else:
                                resume_out = {k: r_res[k] for k in ("ok", "worker_id", "draining", "in_flight_jobs") if k in r_res}
                        except worker_drain.WorkerDrainConflictError:
                            r_msg = "drain was already cleared or replaced by another operator"
                            resume_out, w_errors = {"ok": False, "conflict": True, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                            r_err = _scrub(str(exc), tok, env_tok, drain_token)
                            resume_out, w_errors = {"ok": False, "error": r_err}, [*w_errors, f"resume: {r_err}"]
            if not w_errors and eff_status_fn is not None and valid_settle_timeout > 0:
                if not _wait_worker_converged(eff_status_fn, cp_url, tok, wid=wid, old_wid=old_wid, expected_wid=new_wid, target_version=target_version, allow_insecure_localhost=allow_insecure_localhost, timeout_seconds=valid_settle_timeout, sleep=sleep, monotonic=monotonic):
                    w_errors.append(f"convergence: worker did not report version {target_version} online within {valid_settle_timeout:g}s")
            w_ok = not w_errors
            steps.append({"step": "worker", "ok": w_ok, "status": "updated" if w_ok else "error", "host": host_label, "worker_id": wid, "control_plane_url": cp_url, "drain": drain_out, "self_update": upd_out, "resume": resume_out, **({"error": "; ".join(w_errors)} if w_errors else {})})
            aborted = aborted or (not w_ok)

    if skip_doctor or (apply and aborted):
        steps.append({"step": "doctor", "ok": True, "status": "skipped", "reason": "--skip-doctor" if skip_doctor else "aborted after prior step failure"})
    elif not apply:
        steps.append({"step": "doctor", "ok": True, "status": "dry_run", "target_version": target_version, "repos": eff_repos})
    else:
        try:
            doc_repos = eff_repos if has_explicit_repos else None
            doc_worker_host = host_label if not skip_worker else None
            doc_rep = doctor_fn(fleet_config=fleet_config, fleet_repos=doc_repos, worker_host=doc_worker_host, cloud_gate_url=resolved_gate_url, target_version=target_version) if doctor_fn is not None else doctor_fleet.run_fleet_doctor(fleet_config=fleet_config, fleet_repos=doc_repos, worker_host=doc_worker_host, cloud_gate_url=resolved_gate_url, target_version=target_version, env=safe_env, home=home)
            doc_ok, doc_summary, failed_checks = _summarize_doctor(doc_rep)
            steps.append({"step": "doctor", "ok": doc_ok, "status": "passed" if doc_ok else "failed", "target_version": target_version, "summary": doc_summary, "failed_checks": failed_checks, **({"error": f"fleet doctor reported {len(failed_checks)} failing check(s)"} if not doc_ok else {})})
        except (ValueError, OSError, runners.RunnerError) as exc:
            steps.append({"step": "doctor", "ok": False, "status": "error", "error": _scrub(str(exc), env_tok)})

    overall_ok = all(bool(s.get("ok")) for s in steps)
    return {"schema_version": SCHEMA_VERSION, "mode": "apply" if apply else "dry_run", "ok": overall_ok, "status": ("dry_run" if not apply else "ok") if overall_ok else "failed", "target_version": target_version, "steps": steps, "summary": {"total": len(steps), "ok": sum(1 for s in steps if s.get("ok") and s.get("status") != "skipped"), "skipped": sum(1 for s in steps if s.get("status") == "skipped"), "failed": sum(1 for s in steps if not s.get("ok"))}}


def render_fleet_upgrade_text(report: Mapping[str, Any]) -> str:
    lines = [f"Code Mower upgrade --fleet ({report.get('mode')}, target: v{report.get('target_version')})", f"Status: {report.get('status')} (ok={report.get('ok')})", *(f"- {st.get('step')}: {st.get('status')}" + (f" ({d})" if (d := st.get("error") or st.get("remediation") or st.get("reason") or "") else "") for st in (report.get("steps") or ()) if isinstance(st, Mapping))]
    if report.get("mode") == "dry_run" and report.get("ok"):
        lines.append("Next: rerun with --apply to execute the fleet upgrade.")
    return "\n".join(lines) + "\n"


def main_fleet_upgrade(args: argparse.Namespace) -> int:
    as_json, mode = bool(getattr(args, "json", False)), ("apply" if bool(getattr(args, "apply", False)) else "dry_run")
    conflicts = [f for f, a in _CONFLICT_VALUE_FLAGS if getattr(args, a, None) is not None] + [f for f, a in _CONFLICT_BOOL_FLAGS if getattr(args, a, False)]
    try:
        if conflicts:
            raise UpgradeFleetError(f"--fleet cannot be combined with {', '.join(conflicts)}")
        kw = {k: getattr(args, k, None) for k in ("version", "fleet_config", "cloud_gate_url", "cloud_gate_timeout", "worker_host", "worker_id", "drain_timeout", "env_file")}
        kw.update({k: bool(getattr(args, k, False)) for k in ("allow_insecure_localhost", "apply", "skip_local", "skip_cloud_gate", "skip_worker", "skip_doctor")})
        report = run_fleet_upgrade_orchestrator(**kw)
    except UpgradeFleetError as exc:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "mode": mode, "ok": False, "status": "error", "error": str(exc)}, indent=2, sort_keys=True) if as_json else f"error: {exc}", file=sys.stdout if as_json else sys.stderr)
        return EXIT_ERROR
    print(json.dumps(report, indent=2, sort_keys=True) if as_json else render_fleet_upgrade_text(report), end="\n" if as_json else "")
    return EXIT_OK if report["ok"] else EXIT_FAILED
