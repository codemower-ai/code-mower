"""Fail-closed atomic-CAS worker drain, upgrade, convergence, and resume helper."""
from __future__ import annotations

import ipaddress
import math
import os
import secrets
import socket
import subprocess
import time
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import parse as urlparse

from . import doctor_fleet, runners, self_update, upgrade, worker, worker_drain, worker_service

DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS = 150.0
DEFAULT_REQUESTED_BY = "fleet-upgrade"
RunFn = Callable[..., subprocess.CompletedProcess[str]]


def _sanitized_runner(run: RunFn | None, safe_env: Mapping[str, str]) -> RunFn:
    base_run = subprocess.run if run is None else run
    def _wrapped(*args: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        raw_env = kw.get("env")
        kw["env"] = dict(safe_env) if raw_env is None else {k: v for k, v in raw_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
        return base_run(*args, **kw)
    return _wrapped


def _scrub(msg: str, *secret_vals: str | None) -> str:
    return upgrade._sanitize_error_message(worker._redact_secret(msg, *secret_vals))


def _finite_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return None


def _heartbeat_map(status_payload: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for w in status_payload.get("workers") or ():
        if isinstance(w, Mapping) and isinstance(wid := w.get("worker_id"), str) and wid.strip():
            if (seen := _finite_float(w.get("last_seen_at"))) is not None:
                out[wid.strip()] = seen
    return out


def _is_loopback_host(host: str | None) -> bool:
    h = (host or "").strip().rstrip(".").lower()
    if h in {"localhost", "ip6-localhost", "ip6-loopback"} or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(h)).is_loopback
    except OSError:
        return False


def _validate_cp_url(raw_url: str, *, ssh_host: str | None, allow_insecure_localhost: bool) -> str:
    norm = worker_drain._validate_base_url(raw_url, allow_insecure_localhost=(allow_insecure_localhost and ssh_host is None))
    if ssh_host is not None and _is_loopback_host(urlparse.urlsplit(norm).hostname):
        raise worker_drain.WorkerDrainError(f"refusing loopback control-plane URL {norm!r} for remote worker host {ssh_host!r}")
    return norm


def _is_online_row(row: Any) -> bool:
    return isinstance(row, Mapping) and row.get("stale") is False and row.get("status") == "online"


def _ver_matches(worker_row: Mapping[str, Any], target_version: str) -> bool:
    v = worker_row.get("version")
    return isinstance(v, str) and (nv := doctor_fleet._norm_ver(v)) is not None and doctor_fleet._vers_equal(nv, target_version)


def preflight_worker_host(
    *, ssh_host: str | None, cp_url: str, token: str, worker_id: str, target_version: str,
    explicit_version: bool = False, allow_insecure_localhost: bool = False, env_token: str | None = None,
    worker_status_fn: Callable[..., dict[str, Any]] | None = None, status_fn: Callable[..., dict[str, Any]] | None = None,
    run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
) -> tuple[str | None, str | None]:
    """Validate worker service health/config against its actual LaunchAgent env and check active drains."""
    eff_env = os.environ if env is None else env
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    runner = _sanitized_runner(run, safe_env)
    # Always pass env_file=None so run_worker_service_status validates the worker's actual plist env.
    eff_w_status = worker_status_fn or (lambda **kw: worker_service.run_worker_service_status(host=kw["host"], env_file=None, run=runner, env=safe_env, home=home))
    old_wid: str | None = None
    eff_allow_loc = allow_insecure_localhost and ssh_host is None
    try:
        norm_cp_url = _validate_cp_url(cp_url, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
        st_host = eff_w_status(host=ssh_host)
        if not isinstance(st_host, Mapping):
            raise ValueError("invalid worker service status payload")
        if st_host.get("control_plane_url_conflict"):
            return None, "worker host has conflicting control_plane_url between LaunchAgent plist and worker.env"
        if st_host.get("ok") is not True or st_host.get("healthy") is not True:
            issues = [str(i) for i in (st_host.get("issues") or ()) if isinstance(i, str) and i.strip()]
            return None, f"worker host unhealthy: {_scrub('; '.join(issues) or 'worker service is unhealthy', token, env_token)}"
        if st_host.get("running") is not True:
            return None, "worker host runtime is not verified running (running!=true)"
        if st_host.get("control_plane_auth_ready") is not True:
            return None, "worker host service environment is not auth-ready for its configured LaunchAgent plist"
        host_cp = _validate_cp_url(str(st_host.get("control_plane_url") or ""), ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
        if host_cp != norm_cp_url:
            return None, f"control-plane mismatch: drain target {norm_cp_url} != worker host {host_cp}"
        raw_wid = st_host.get("worker_id")
        old_wid = raw_wid.strip() if isinstance(raw_wid, str) and raw_wid.strip() else None
        if not old_wid:
            return None, "worker host status did not report a valid worker_id"
        if worker_id != worker_drain.GLOBAL_DRAIN_TARGET and old_wid != worker_id:
            return None, f"worker_id mismatch: --worker-id {worker_id!r} != target host ({old_wid})"
        if not explicit_version and isinstance(hv := st_host.get("version"), str) and (nv := doctor_fleet._norm_ver(hv)) and self_update._parse_version(nv) > self_update._parse_version(target_version):
            return None, f"worker version {nv} is ahead of target {target_version}; pass --version {target_version} to pin"
    except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, ValueError, OSError) as exc:
        return None, f"worker_status: {_scrub(str(exc), token, env_token)}"
    if status_fn is not None:
        try:
            pre_st = status_fn(norm_cp_url, token, allow_insecure_localhost=eff_allow_loc)
            markers = worker_drain._drain_markers(pre_st.get("draining_workers")) if isinstance(pre_st, Mapping) else None
            if markers is None:
                return None, "drain: control-plane /worker/status returned invalid drain markers"
            if worker_id in markers or worker_drain.GLOBAL_DRAIN_TARGET in markers or bool(pre_st.get("global_draining")) or (worker_id == worker_drain.GLOBAL_DRAIN_TARGET and bool(markers)):
                return None, f"drain: refusing to start upgrade while drain is already active for {worker_id}"
            if old_wid not in _heartbeat_map(pre_st) or not any(_is_online_row(w) and w.get("worker_id") == old_wid for w in (pre_st.get("workers") or ())):
                return None, f"targeted worker {old_wid!r} is not registered online in control-plane /worker/status"
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            return None, f"drain: {_scrub(str(exc), token, env_token)}"
    return old_wid, None


def _verify_active_drain_and_baseline(
    status_fn: Callable[..., dict[str, Any]], cp_url: str, token: str, *, wid: str, target_worker_id: str | None,
    drain_resp: Mapping[str, Any], allow_insecure_localhost: bool,
) -> tuple[dict[str, float] | None, set[str], str | None]:
    st = status_fn(cp_url, token, allow_insecure_localhost=allow_insecure_localhost)
    if not isinstance(st, Mapping):
        return None, set(), "control-plane /worker/status returned invalid payload before worker update"
    markers = worker_drain._drain_markers(st.get("draining_workers"))
    if markers is None:
        return None, set(), "control-plane /worker/status returned invalid drain markers before worker update"
    if wid not in markers or not worker_drain._marker_matches(markers[wid], drain_resp):
        return None, set(), f"worker drain ({wid}) was cleared or replaced before worker update started"
    is_drained, remaining = worker_drain.is_target_drained(st, worker_id=wid)
    if not is_drained:
        return None, set(), f"worker drain ({wid}) is no longer drained before worker update ({remaining} in-flight job(s))"
    seen_map = _heartbeat_map(st)
    online_ids = {w["worker_id"].strip() for w in (st.get("workers") or ()) if _is_online_row(w) and isinstance(w.get("worker_id"), str) and w["worker_id"].strip()}
    target_row = next((w for w in (st.get("workers") or ()) if _is_online_row(w) and w.get("worker_id") == target_worker_id), None)
    if not target_worker_id or target_worker_id not in seen_map or target_row is None:
        return None, set(), f"targeted worker {target_worker_id or wid!r} is not registered online in control-plane /worker/status before worker update"
    if target_row.get("draining") is not True or target_row.get("drained") is not True or target_row.get("in_flight_jobs") != 0:
        return None, set(), f"targeted worker {target_worker_id!r} is not drained in control-plane /worker/status before worker update"
    return seen_map, online_ids, None


def wait_worker_converged(
    status_fn: Callable[..., dict[str, Any]], cp_url: str, token: str, *, wid: str, old_wid: str | None,
    expected_wid: str | None, target_version: str, pre_upgrade_seen: Mapping[str, float] | None = None,
    pre_upgrade_online: Collection[str] | None = None,
    allow_insecure_localhost: bool = False, timeout_seconds: float = DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until the upgraded worker reports a fresh online heartbeat at target_version before deadline."""
    valid_timeout = worker_drain._validate_timeout(timeout_seconds, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    target_id = expected_wid or (old_wid if wid == worker_drain.GLOBAL_DRAIN_TARGET else wid)
    if not target_id:
        return False
    baseline = dict(pre_upgrade_seen or {})
    collision_ids = set(pre_upgrade_online) if pre_upgrade_online is not None else set(baseline)
    if old_wid and target_id != old_wid and target_id in collision_ids:
        return False
    deadline = float(monotonic()) + valid_timeout
    while True:
        if (rem := deadline - float(monotonic())) <= 0:
            return False
        with suppress(worker_drain.WorkerDrainError, ValueError):
            kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem), "_deadline": deadline, "_monotonic": monotonic} if status_fn is worker_drain.fetch_worker_status else {}
            st = status_fn(cp_url, token, allow_insecure_localhost=allow_insecure_localhost, **kw)
            if float(monotonic()) > deadline:
                return False
            online = [w for w in (st.get("workers") or ()) if _is_online_row(w)]
            has_fresh = any(
                w.get("worker_id") == target_id and _ver_matches(w, target_version)
                and (seen := _finite_float(w.get("last_seen_at"))) is not None
                and (target_id not in baseline or seen > baseline[target_id])
                for w in online
            )
            old_still_online = bool(old_wid and old_wid != target_id and any(w.get("worker_id") == old_wid for w in online))
            if has_fresh and not old_still_online:
                return True
        if (rem_sleep := deadline - float(monotonic())) <= 0:
            return False
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_sleep))


def upgrade_worker_safely(
    *, cp_url: str, token: str, target_version: str, ssh_host: str | None = None,
    worker_id: str = worker_drain.GLOBAL_DRAIN_TARGET, explicit_version: bool = False,
    drain_timeout: float = worker_drain.DEFAULT_WAIT_TIMEOUT_SECONDS,
    settle_timeout: float = DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS, requested_by: str = DEFAULT_REQUESTED_BY,
    allow_insecure_localhost: bool = False, env_token: str | None = None,
    drain_fn: Callable[..., dict[str, Any]] | None = None, worker_update_fn: Callable[..., dict[str, Any]] | None = None,
    resume_fn: Callable[..., dict[str, Any]] | None = None, status_fn: Callable[..., dict[str, Any]] | None = None,
    worker_status_fn: Callable[..., dict[str, Any]] | None = None, run: RunFn | None = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
    env: Mapping[str, str] | None = None, home: Path | None = None,
) -> dict[str, Any]:
    """Drain with atomic CAS, revalidate ownership, upgrade worker, resume CAS, and verify fresh heartbeat."""
    eff_allow_loc = allow_insecure_localhost and ssh_host is None
    norm_cp_url = _validate_cp_url(cp_url, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
    clean_tok = worker._validate_secret_token(token, worker.WORKER_TOKEN_ENV_KEY)
    wid = worker_drain._validate_worker_id(worker_id)
    valid_ver = self_update.validate_version(target_version)
    valid_drain_timeout = worker_drain._validate_timeout(drain_timeout, "drain_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    valid_settle_timeout = worker_drain._validate_timeout(settle_timeout, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    eff_env = os.environ if env is None else env
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    runner = _sanitized_runner(run, safe_env)
    host_label = ssh_host or "local"
    eff_drain, eff_resume = (drain_fn or worker_drain.drain_and_wait), (resume_fn or worker_drain.request_worker_resume)
    # Never disable status_fn when a custom drain_fn is provided; pre-update revalidation and convergence stay mandatory.
    eff_status_fn = status_fn or worker_drain.fetch_worker_status
    eff_upd = worker_update_fn or (lambda **kw: worker_service.run_worker_self_update(version=kw["version"], host=kw["host"], env_file=None, apply=True, run=runner, env=safe_env, home=home))
    drain_reason = f"fleet upgrade to {valid_ver} [{secrets.token_hex(4)}]"
    drain_out, upd_out, resume_out, w_errors = None, None, None, []
    drain_token, d_res, new_wid, pre_upgrade_seen, pre_upgrade_online = None, None, None, {}, set()

    old_wid, pre_err = preflight_worker_host(
        ssh_host=ssh_host, cp_url=norm_cp_url, token=clean_tok, worker_id=wid, target_version=valid_ver,
        explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, env_token=env_token,
        worker_status_fn=worker_status_fn, status_fn=eff_status_fn, run=runner, env=safe_env, home=home,
    )
    if pre_err is not None:
        w_errors.append(pre_err)
    else:
        try:
            def _record_tok(resp: Mapping[str, Any]) -> None:
                nonlocal drain_token
                if isinstance(dt := resp.get("drain_token"), str) and dt.strip():
                    drain_token = dt.strip()

            try:
                d_kw: dict[str, Any] = {"worker_id": wid, "reason": drain_reason, "requested_by": requested_by, "if_not_draining": True, "wait": True, "timeout_seconds": valid_drain_timeout, "allow_insecure_localhost": eff_allow_loc}
                if eff_drain is worker_drain.drain_and_wait:
                    d_kw.update({"on_acquired": _record_tok, "sleep": sleep, "monotonic": monotonic})
                d_res = eff_drain(norm_cp_url, clean_tok, **d_kw)
                if isinstance(d_res, Mapping):
                    _record_tok(d_res)
                if not isinstance(d_res, Mapping) or d_res.get("ok") is not True or d_res.get("drained") is not True or drain_token is None or (d_res.get("reason") is not None and d_res.get("reason") != drain_reason):
                    raise worker_drain.WorkerDrainError("worker drain did not complete cleanly")
                drain_out = {k: d_res[k] for k in ("ok", "worker_id", "draining", "drained", "in_flight_jobs", "waited", "polls", "elapsed_seconds") if k in d_res}
            except worker_drain.WorkerDrainConflictError as exc:
                w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token)}")
            except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                if isinstance(et := getattr(exc, "drain_token", None), str) and et.strip():
                    drain_token = et.strip()
                w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token, drain_token)}")

            if not w_errors:
                old_wid, post_err = preflight_worker_host(
                    ssh_host=ssh_host, cp_url=norm_cp_url, token=clean_tok, worker_id=wid, target_version=valid_ver,
                    explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, env_token=env_token,
                    worker_status_fn=worker_status_fn, status_fn=None, run=runner, env=safe_env, home=home,
                )
                if post_err is not None:
                    w_errors.append(post_err)

            if not w_errors and d_res is not None:
                try:
                    seen_map, online_ids, own_err = _verify_active_drain_and_baseline(eff_status_fn, norm_cp_url, clean_tok, wid=wid, target_worker_id=old_wid, drain_resp=d_res, allow_insecure_localhost=eff_allow_loc)
                    if own_err is not None:
                        w_errors.append(f"drain: {_scrub(own_err, clean_tok, env_token, drain_token)}")
                    elif seen_map is not None:
                        pre_upgrade_seen, pre_upgrade_online = seen_map, online_ids
                except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                    w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token, drain_token)}")

            if not w_errors:
                try:
                    u_res = eff_upd(version=valid_ver, host=ssh_host, apply=True)
                    rst = u_res.get("restart") if isinstance(u_res, Mapping) else None
                    svc = u_res.get("service") if isinstance(u_res, Mapping) else None
                    if not isinstance(u_res, Mapping) or u_res.get("ok") is not True:
                        u_err = _scrub(str((u_res or {}).get("error") or "worker self-update failed"), clean_tok, env_token, drain_token)
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    elif not isinstance(rst, Mapping) or rst.get("ok") is not True or rst.get("restarted") is not True:
                        u_err = "worker self-update did not verify a daemon restart (restart.restarted!=true)"
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    elif not isinstance(svc, Mapping) or svc.get("ok") is not True or svc.get("healthy") is not True or svc.get("running") is not True or not _ver_matches(svc, valid_ver):
                        u_err = f"worker runtime verification failed after restart (expected healthy running v{valid_ver})"
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    else:
                        upd_out = {k: u_res[k] for k in ("ok", "status", "host", "before_version", "after_version") if k in u_res}
                        if isinstance(sw := svc.get("worker_id"), str) and sw.strip():
                            new_wid = sw.strip()
                except (worker_service.WorkerServiceError, ValueError, OSError) as exc:
                    u_err = _scrub(str(exc), clean_tok, env_token, drain_token)
                    upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
        finally:
            if drain_token is not None:
                try:
                    r_res = eff_resume(norm_cp_url, clean_tok, worker_id=wid, expected_drain_token=drain_token, expected_reason=drain_reason, expected_requested_by=requested_by, allow_insecure_localhost=eff_allow_loc)
                    if not isinstance(r_res, Mapping) or r_res.get("ok") is not True or r_res.get("draining") is not False:
                        r_msg = "worker is still draining after resume" if (isinstance(r_res, Mapping) and r_res.get("ok") is True and r_res.get("draining") is True) else "control-plane returned invalid resume response"
                        resume_out, w_errors = {"ok": False, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                    else:
                        resume_out = {k: r_res[k] for k in ("ok", "worker_id", "draining", "in_flight_jobs") if k in r_res}
                except worker_drain.WorkerDrainConflictError:
                    r_msg = "drain was already cleared or replaced by another operator"
                    resume_out, w_errors = {"ok": False, "conflict": True, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                    r_err = _scrub(str(exc), clean_tok, env_token, drain_token)
                    resume_out, w_errors = {"ok": False, "error": r_err}, [*w_errors, f"resume: {r_err}"]

    if not w_errors:
        # When worker_id does not rotate across restart, require a post-restart baseline sample within settle_timeout so heartbeats emitted during install cannot satisfy convergence.
        settle_deadline = float(monotonic()) + valid_settle_timeout
        target_id = new_wid or (old_wid if wid == worker_drain.GLOBAL_DRAIN_TARGET else wid)
        if target_id and old_wid and target_id != old_wid and target_id in pre_upgrade_online:
            w_errors.append(f"convergence: rotated worker_id {target_id!r} was already active on another worker before upgrade")
        if not w_errors and target_id and target_id == old_wid:
            try:
                if (rem_b := settle_deadline - float(monotonic())) <= 0:
                    raise worker_drain.WorkerDrainError("convergence timeout exceeded before post-restart baseline")
                b_kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem_b), "_deadline": settle_deadline, "_monotonic": monotonic} if eff_status_fn is worker_drain.fetch_worker_status else {}
                post_st = eff_status_fn(norm_cp_url, clean_tok, allow_insecure_localhost=eff_allow_loc, **b_kw)
                if float(monotonic()) > settle_deadline:
                    raise worker_drain.WorkerDrainError("convergence timeout exceeded during post-restart baseline")
                if not isinstance(post_st, Mapping):
                    raise ValueError("invalid /worker/status payload after worker restart")
                post_seen = _heartbeat_map(post_st).get(target_id)
                if post_seen is None:
                    raise ValueError(f"missing post-restart heartbeat baseline for worker {target_id!r}")
                pre_upgrade_seen[target_id] = max(pre_upgrade_seen.get(target_id, post_seen), post_seen)
            except (worker_drain.WorkerDrainError, ValueError) as exc:
                w_errors.append(f"convergence: failed to capture post-restart heartbeat baseline: {_scrub(str(exc), clean_tok, env_token, drain_token)}")
        if not w_errors:
            rem_wait = settle_deadline - float(monotonic())
            if rem_wait <= 0 or not wait_worker_converged(eff_status_fn, norm_cp_url, clean_tok, wid=wid, old_wid=old_wid, expected_wid=new_wid, target_version=valid_ver, pre_upgrade_seen=pre_upgrade_seen, pre_upgrade_online=pre_upgrade_online, allow_insecure_localhost=eff_allow_loc, timeout_seconds=rem_wait, sleep=sleep, monotonic=monotonic):
                w_errors.append(f"convergence: worker did not report a fresh online heartbeat at version {valid_ver} within {valid_settle_timeout:g}s")

    w_ok = not w_errors
    return {"step": "worker", "ok": w_ok, "status": "updated" if w_ok else "error", "host": host_label, "worker_id": wid, "control_plane_url": norm_cp_url, "drain": drain_out, "self_update": upd_out, "resume": resume_out, **({"error": "; ".join(w_errors)} if w_errors else {})}
