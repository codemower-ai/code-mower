"""Fail-closed worker host preflight and post-upgrade convergence checks."""
from __future__ import annotations

import http.client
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
from urllib import error as urlerror, parse as urlparse, request as urlrequest

from . import doctor_fleet, runners, self_update, upgrade, worker, worker_drain, worker_service

# Covers 120s worker staleness window + restart + pre-resume draining heartbeats + post-resume convergence heartbeats.
DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS = 270.0
DEFAULT_REQUESTED_BY = "fleet-upgrade"
RunFn = Callable[..., subprocess.CompletedProcess[str]]


def _no_proxy_http_get(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int | None, bytes, str | None]:
    req = urlrequest.Request(url, method="GET")
    for k, v in headers.items():
        (req.add_unredirected_header if k.lower() == "authorization" else req.add_header)(k, v)
    try:
        with urlrequest.build_opener(urlrequest.ProxyHandler({}), worker._NoRedirectHandler()).open(req, timeout=timeout) as resp:
            status, raw = int(getattr(resp, "status", 200)), resp.read(worker.MAX_RESPONSE_BYTES + 1)
    except urlerror.HTTPError as exc:
        code = int(exc.code)
        with suppress(Exception):
            exc.close()
        return code, b"", None
    except worker.WorkerControlPlaneError as exc:
        return exc.status_code, b"", str(exc)
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        return None, b"", type(exc).__name__
    return (status, b"", f"response exceeded {worker.MAX_RESPONSE_BYTES} bytes") if len(raw) > worker.MAX_RESPONSE_BYTES else (status, raw, None)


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
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        try:
            fval = float(val)
        except (OverflowError, TypeError, ValueError):
            return None
        if math.isfinite(fval):
            return fval
    return None


def _heartbeat_map(status_payload: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for w in status_payload.get("workers") or ():
        if isinstance(w, Mapping) and isinstance(wid := w.get("worker_id"), str) and wid.strip():
            if (seen := _finite_float(w.get("last_seen_at"))) is not None:
                out[wid.strip()] = seen
    return out


def _is_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_loopback or ip.is_unspecified or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None and (ip.ipv4_mapped.is_loopback or ip.ipv4_mapped.is_unspecified))


def _is_loopback_host(host: str | None) -> bool:
    raw = (host or "").strip()
    if not raw or "%" in raw:
        return True
    try:
        h = raw.encode("ascii").decode("idna").rstrip(".").lower()
    except UnicodeError:
        return True
    if h in {"localhost", "ip6-localhost", "ip6-loopback"} or h.endswith(".localhost"):
        return True
    try:
        return _is_local_ip(ipaddress.ip_address(h))
    except ValueError:
        pass
    try:
        return _is_local_ip(ipaddress.IPv4Address(socket.inet_aton(h)))
    except OSError:
        return False


def _validate_cp_url(raw_url: str, *, ssh_host: str | None, allow_insecure_localhost: bool) -> str:
    norm = worker_drain._validate_base_url(raw_url, allow_insecure_localhost=(allow_insecure_localhost and ssh_host is None))
    if ssh_host is not None:
        parsed = urlparse.urlsplit(norm)
        if "%" in parsed.netloc or _is_loopback_host(parsed.hostname):
            raise worker_drain.WorkerDrainError(f"refusing loopback or encoded control-plane URL {norm!r} for remote worker host {ssh_host!r}")
    return norm


def _is_online_row(row: Any) -> bool:
    return isinstance(row, Mapping) and row.get("stale") is False and row.get("status") == "online"


def _is_confirmed_offline(row: Mapping[str, Any]) -> bool:
    return row.get("stale") is True and row.get("status") == "stale" and _finite_float(row.get("last_seen_at")) is not None


def _ver_matches(worker_row: Mapping[str, Any], target_version: str) -> bool:
    v = worker_row.get("version")
    return isinstance(v, str) and (nv := doctor_fleet._norm_ver(v)) is not None and doctor_fleet._vers_equal(nv, target_version)


def preflight_worker_host(
    *, ssh_host: str | None, cp_url: str, token: str, worker_id: str, target_version: str,
    explicit_version: bool = False, allow_insecure_localhost: bool = False, check_control_plane: bool = True,
    check_active_drains: bool = True, env_token: str | None = None, worker_status_fn: Callable[..., dict[str, Any]] | None = None,
    status_fn: Callable[..., dict[str, Any]] | None = None,
    run: RunFn | None = None, env: Mapping[str, str] | None = None, home: Path | None = None,
    deadline: float | None = None, monotonic: Callable[[], float] = time.monotonic,
) -> tuple[str | None, str | None]:
    """Validate worker service health/config against its actual LaunchAgent env and check active drains."""
    if deadline is not None:
        if (deadline := _finite_float(deadline)) is None:
            return None, "worker_status: invalid non-finite deadline"
    eff_env = os.environ if env is None else env
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    base_runner = _sanitized_runner(run, safe_env)

    def _bounded_runner(*a: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        if deadline is not None:
            if (rem := deadline - float(monotonic())) <= 0:
                raise subprocess.TimeoutExpired(a[0] if a else "worker_status", 0.0)
            raw_to = kw.get("timeout")
            kw["timeout"] = min(float(raw_to), rem) if isinstance(raw_to, (int, float)) else rem
        return base_runner(*a, **kw)

    runner = _bounded_runner if deadline is not None else base_runner
    old_wid: str | None = None
    eff_allow_loc = allow_insecure_localhost and ssh_host is None
    try:
        valid_wid = worker_drain._validate_worker_id(worker_id)
        norm_cp_url = _validate_cp_url(cp_url, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)

        def _bounded_get(u: str, h: Mapping[str, str], t: float) -> tuple[int | None, bytes, str | None]:
            assert deadline is not None
            now_req = float(monotonic())
            if (rem := deadline - now_req) <= 0:
                return None, b"", "drain_timeout exceeded"
            req_deadline = min(deadline, now_req + t)
            req = urlrequest.Request(u, method="GET")
            for k, v in h.items():
                (req.add_unredirected_header if k.lower() == "authorization" else req.add_header)(k, v)
            opener = worker_drain._build_deadline_opener(req_deadline, monotonic, disable_proxies=norm_cp_url.lower().startswith("http://"))
            try:
                with opener.open(req, timeout=min(t, rem)) as resp:
                    code = int(getattr(resp, "status", 200))
                    raw = worker_drain._read_response_body(resp, context="worker_status", deadline=req_deadline, monotonic=monotonic)
            except urlerror.HTTPError as exc:
                code = int(exc.code)
                with suppress(Exception):
                    exc.close()
                return code, b"", None
            except (worker.WorkerControlPlaneError, worker_drain.WorkerDrainError, urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                return getattr(exc, "status_code", None), b"", type(exc).__name__
            return code, raw, None

        eff_http = _bounded_get if (check_control_plane and deadline is not None) else (_no_proxy_http_get if (check_control_plane and norm_cp_url.lower().startswith("http://")) else None)
        # Always pass env_file=None so run_worker_service_status validates the worker's actual plist env & credentials.
        eff_w_status = worker_status_fn or (
            lambda **kw: worker_service.run_worker_service_status(
                host=kw["host"], env_file=None, check_control_plane=check_control_plane,
                control_plane_url=(norm_cp_url if check_control_plane else None),
                http_get=eff_http, run=runner, env=safe_env, home=home,
            )
        )
        if deadline is not None and float(monotonic()) >= deadline:
            return None, "worker_status: deadline exceeded before host preflight"
        st_host = eff_w_status(host=ssh_host)
        if deadline is not None and float(monotonic()) > deadline:
            return None, "worker_status: deadline exceeded during host preflight"
        if not isinstance(st_host, Mapping):
            raise ValueError("invalid worker service status payload")
        if st_host.get("control_plane_url_conflict"):
            return None, "worker host has conflicting control_plane_url between LaunchAgent plist and worker.env"
        if st_host.get("ok") is not True or st_host.get("healthy") is not True:
            raw_issues = st_host.get("issues")
            issues = [str(i) for i in raw_issues if isinstance(i, str) and i.strip()] if isinstance(raw_issues, (list, tuple)) else []
            cp_err = str(st_host.get("control_plane_error") or "").strip()
            detail = "; ".join([*issues, *([cp_err] if cp_err else [])]) or "worker service is unhealthy"
            return None, f"worker host unhealthy: {_scrub(detail, token, env_token)}"
        if st_host.get("running") is not True:
            return None, "worker host runtime is not verified running (running!=true)"
        if st_host.get("control_plane_auth_ready") is not True:
            return None, "worker host service environment is not auth-ready for its configured LaunchAgent plist"
        if check_control_plane:
            if st_host.get("control_plane_checked") is not True or st_host.get("control_plane_ok") is not True:
                cp_err = str(st_host.get("control_plane_error") or "LaunchAgent control-plane credential check failed")
                return None, f"worker host credential check failed: {_scrub(cp_err, token, env_token)}"
            cp_rep = st_host.get("control_plane")
            cp_ws = cp_rep.get("worker_status") if isinstance(cp_rep, Mapping) else None
            if not isinstance(cp_rep, Mapping) or cp_rep.get("ok") is not True or not isinstance(cp_ws, Mapping) or cp_ws.get("ok") is not True or cp_ws.get("worker_online") is not True:
                return None, "worker host control-plane check did not confirm worker is registered online"
        host_cp = _validate_cp_url(str(st_host.get("control_plane_url") or ""), ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
        if host_cp != norm_cp_url:
            return None, f"control-plane mismatch: drain target {norm_cp_url} != worker host {host_cp}"
        raw_wid = st_host.get("worker_id")
        old_wid = worker_drain._validate_worker_id(raw_wid.strip() if isinstance(raw_wid, str) else raw_wid)
        if old_wid == worker_drain.GLOBAL_DRAIN_TARGET:
            return None, "worker host status reported invalid wildcard worker_id '*'"
        if valid_wid != worker_drain.GLOBAL_DRAIN_TARGET and old_wid != valid_wid:
            return None, f"worker_id mismatch: --worker-id {valid_wid!r} != target host ({old_wid})"
        if not explicit_version:
            hv = st_host.get("version")
            nv = doctor_fleet._norm_ver(hv) if isinstance(hv, str) else None
            if nv is None:
                return None, f"worker host reported missing or invalid version; pass --version {target_version} to pin"
            if self_update._parse_version(nv) > self_update._parse_version(target_version):
                return None, f"worker version {nv} is ahead of target {target_version}; pass --version {target_version} to pin"
    except (worker.WorkerError, worker_drain.WorkerDrainError, worker_service.WorkerServiceError, runners.RunnerError, subprocess.SubprocessError, ValueError, OSError) as exc:
        return None, f"worker_status: {_scrub(str(exc), token, env_token)}"
    if check_control_plane:
        eff_status_fn = status_fn or worker_drain.fetch_worker_status
        try:
            st_kw: dict[str, Any] = {}
            if deadline is not None:
                if (rem_s := deadline - float(monotonic())) <= 0:
                    return None, "drain: deadline exceeded before control-plane status check"
                if eff_status_fn is worker_drain.fetch_worker_status:
                    st_kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem_s), "_deadline": deadline, "_monotonic": monotonic}
            pre_st = eff_status_fn(norm_cp_url, token, allow_insecure_localhost=eff_allow_loc, **st_kw)
            if deadline is not None and float(monotonic()) > deadline:
                return None, "drain: deadline exceeded during control-plane status check"
            if not isinstance(pre_st, Mapping) or not isinstance(pre_st.get("workers"), list):
                return None, "drain: control-plane /worker/status returned invalid payload"
            if check_active_drains:
                markers = worker_drain._drain_markers(pre_st.get("draining_workers"))
                if markers is None:
                    return None, "drain: control-plane /worker/status returned invalid drain markers"
                if worker_id in markers or worker_drain.GLOBAL_DRAIN_TARGET in markers or bool(pre_st.get("global_draining")) or (worker_id == worker_drain.GLOBAL_DRAIN_TARGET and bool(markers)):
                    return None, f"drain: refusing to start upgrade while drain is already active for {worker_id}"
            live_row = next((w for w in pre_st["workers"] if _is_online_row(w) and w.get("worker_id") == old_wid), None)
            if old_wid not in _heartbeat_map(pre_st) or live_row is None:
                return None, f"targeted worker {old_wid!r} is not registered online in control-plane /worker/status"
            if not explicit_version:
                rv = live_row.get("version")
                rnv = doctor_fleet._norm_ver(rv) if isinstance(rv, str) else None
                if rnv is None:
                    return None, f"running worker {old_wid!r} reported invalid version; pass --version {target_version} to pin"
                if self_update._parse_version(rnv) > self_update._parse_version(target_version):
                    return None, f"running worker version {rnv} is ahead of target {target_version}; pass --version {target_version} to pin"
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            return None, f"drain: {_scrub(str(exc), token, env_token)}"
    return old_wid, None


def wait_worker_converged(
    status_fn: Callable[..., dict[str, Any]], cp_url: str, token: str, *, wid: str, old_wid: str | None,
    expected_wid: str | None, target_version: str, pre_upgrade_seen: Mapping[str, float] | None = None,
    pre_upgrade_online: Collection[str] | None = None, allow_insecure_localhost: bool = False,
    timeout_seconds: float = DEFAULT_WORKER_SETTLE_TIMEOUT_SECONDS,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until the upgraded worker reports a fresh non-draining online heartbeat at target_version before deadline."""
    valid_timeout = worker_drain._validate_timeout(timeout_seconds, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    clean_old_wid = old_wid.strip() if isinstance(old_wid, str) and old_wid.strip() else None
    if not clean_old_wid:
        return False
    target_id = expected_wid or (clean_old_wid if wid == worker_drain.GLOBAL_DRAIN_TARGET else wid)
    if not target_id:
        return False
    baseline: dict[str, float] = {}
    if pre_upgrade_seen is not None:
        if not isinstance(pre_upgrade_seen, Mapping):
            return False
        for k, v in pre_upgrade_seen.items():
            if not isinstance(k, str) or (fv := _finite_float(v)) is None:
                return False
            baseline[k] = fv
    if clean_old_wid not in baseline:
        return False
    if target_id != clean_old_wid:
        if pre_upgrade_online is None or isinstance(pre_upgrade_online, (str, bytes, bytearray)) or not isinstance(pre_upgrade_online, Collection):
            return False
        online_set: set[str] = set()
        for item in pre_upgrade_online:
            if not isinstance(item, str) or not item.strip():
                return False
            online_set.add(item.strip())
        if target_id in online_set:
            return False
    anchors = [v for v in (baseline.get(target_id), baseline.get(clean_old_wid)) if v is not None]
    min_seen: float | None = max(anchors) if anchors else None
    max_old_seen: float | None = baseline.get(clean_old_wid)
    rotated = target_id != clean_old_wid
    saw_blocked = True
    deadline = float(monotonic()) + valid_timeout
    while True:
        if (rem := deadline - float(monotonic())) <= 0:
            return False
        with suppress(worker_drain.WorkerDrainError, ValueError):
            kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem), "_deadline": deadline, "_monotonic": monotonic} if status_fn is worker_drain.fetch_worker_status else {}
            st = status_fn(cp_url, token, allow_insecure_localhost=allow_insecure_localhost, **kw)
            if float(monotonic()) > deadline:
                return False
            if isinstance(st, Mapping):
                all_rows = [w for w in (st.get("workers") or ()) if isinstance(w, Mapping)]
                old_rows = [w for w in all_rows if rotated and w.get("worker_id") == clean_old_wid]
                for old_row in old_rows:
                    if (old_seen := _finite_float(old_row.get("last_seen_at"))) is not None:
                        min_seen = old_seen if min_seen is None else max(min_seen, old_seen)
                        max_old_seen = old_seen if max_old_seen is None else max(max_old_seen, old_seen)
                old_alive = bool(rotated and (not old_rows or any(not (_is_confirmed_offline(w) and (os_v := _finite_float(w.get("last_seen_at"))) is not None and (max_old_seen is None or os_v >= max_old_seen)) for w in old_rows)))
                target_rows = [w for w in all_rows if w.get("worker_id") == target_id]
                target_row = next((w for w in target_rows if _is_online_row(w)), None)
                target_not_online = bool(target_rows) and any(not _is_online_row(w) for w in target_rows)
                for tr in target_rows:
                    if not _is_online_row(tr) and (tr_seen := _finite_float(tr.get("last_seen_at"))) is not None:
                        min_seen = tr_seen if min_seen is None else max(min_seen, tr_seen)
                seen = _finite_float(target_row.get("last_seen_at")) if target_row is not None else None
                markers = worker_drain._drain_markers(st.get("draining_workers"))
                is_draining = (
                    markers is None
                    or wid in markers
                    or target_id in markers
                    or worker_drain.GLOBAL_DRAIN_TARGET in markers
                    or st.get("global_draining") is not False
                    or (target_row is not None and target_row.get("draining") is not False)
                )
                ver_mismatch = target_row is not None and not _ver_matches(target_row, target_version)
                if old_alive or is_draining or ver_mismatch or target_not_online or target_row is None or seen is None:
                    saw_blocked = True
                    if seen is not None:
                        min_seen = seen if min_seen is None else max(min_seen, seen)
                elif saw_blocked:
                    saw_blocked = False
                    min_seen = seen if min_seen is None else max(min_seen, seen)
                elif min_seen is not None and seen > min_seen:
                    return True
        if (rem_sleep := deadline - float(monotonic())) <= 0:
            return False
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_sleep))


def _validate_drain_ownership(drain_resp: Any, wid: str) -> tuple[float | None, str | None]:
    if not isinstance(drain_resp, Mapping) or not all(k in drain_resp for k in ("reason", "requested_by", "requested_at", "drain_id")):
        return None, "worker drain response missing ownership marker fields"
    try:
        worker_drain._validate_worker_id(wid)
        if "worker_id" in drain_resp and drain_resp.get("worker_id") != wid:
            return None, f"worker drain response worker_id mismatch ({drain_resp.get('worker_id')!r} != {wid!r})"
        worker_drain._validate_text(drain_resp.get("reason"), name="reason", max_len=worker_drain.MAX_REASON_LEN)
        worker_drain._validate_text(drain_resp.get("requested_by"), name="requested_by", max_len=worker_drain.MAX_REQUESTED_BY_LEN)
        worker_drain._validate_drain_id(drain_resp.get("drain_id"))
        req_at = worker_drain._validate_timeout(drain_resp.get("requested_at"), "requested_at", allow_zero=True)
    except worker_drain.WorkerDrainError as exc:
        return None, f"worker drain response invalid ownership marker: {exc}"
    return req_at, None


def _verify_active_drain_and_baseline(
    status_fn: Callable[..., dict[str, Any]], cp_url: str, token: str, *, wid: str, target_worker_id: str | None,
    target_version: str, explicit_version: bool, drain_resp: Mapping[str, Any], allow_insecure_localhost: bool,
    deadline: float, sleep: Callable[[float], Any], monotonic: Callable[[], float],
) -> tuple[dict[str, float] | None, set[str], str | None, bool]:
    """Poll until our drain is verified active and the target worker reports a fresh post-drain idle heartbeat."""
    if (valid_dl := _finite_float(deadline)) is None:
        return None, set(), "invalid non-finite deadline before worker update", False
    deadline = valid_dl
    if not target_worker_id or not target_worker_id.strip():
        return None, set(), "missing target_worker_id before worker update", False
    if wid not in (worker_drain.GLOBAL_DRAIN_TARGET, target_worker_id):
        return None, set(), f"worker drain ({wid}) does not cover target worker_id {target_worker_id!r}", False
    req_at, own_err = _validate_drain_ownership(drain_resp, wid)
    if own_err is not None or req_at is None:
        return None, set(), own_err or "worker drain response missing valid ownership fields", False
    last_err = f"targeted worker {target_worker_id or wid!r} did not report a fresh idle post-drain heartbeat before deadline"
    while True:
        if (rem := deadline - float(monotonic())) <= 0:
            return None, set(), last_err, False
        try:
            req_kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem), "_deadline": deadline, "_monotonic": monotonic} if status_fn is worker_drain.fetch_worker_status else {}
            st = status_fn(cp_url, token, allow_insecure_localhost=allow_insecure_localhost, **req_kw)
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            last_err = _scrub(str(exc), token)
        else:
            if float(monotonic()) > deadline:
                return None, set(), last_err, False
            parsed_st = worker_drain._parse_status_snapshot(st) if isinstance(st, Mapping) else None
            if parsed_st is None:
                last_err = "control-plane /worker/status returned invalid payload before worker update"
            elif wid not in parsed_st[0] or not worker_drain._marker_matches(parsed_st[0][wid], drain_resp):
                return None, set(), f"worker drain ({wid}) was cleared or replaced before worker update started", True
            else:
                is_drained, remaining = worker_drain.is_target_drained(st, worker_id=wid)
                seen_map = _heartbeat_map(st)
                online_ids = {w["worker_id"].strip() for w in (st.get("workers") or ()) if isinstance(w, Mapping) and not _is_confirmed_offline(w) and isinstance(w.get("worker_id"), str) and w["worker_id"].strip()}
                target_row = next((w for w in (st.get("workers") or ()) if _is_online_row(w) and w.get("worker_id") == target_worker_id), None)
                if not target_worker_id or target_worker_id not in seen_map or target_row is None:
                    last_err = f"targeted worker {target_worker_id or wid!r} is not registered online in control-plane /worker/status before worker update"
                else:
                    if not explicit_version:
                        rv = target_row.get("version")
                        rnv = doctor_fleet._norm_ver(rv) if isinstance(rv, str) else None
                        if rnv is None:
                            return None, set(), f"running worker {target_worker_id!r} reported invalid version; pass --version {target_version} to pin", False
                        if self_update._parse_version(rnv) > self_update._parse_version(target_version):
                            return None, set(), f"running worker version {rnv} is ahead of target {target_version}; pass --version {target_version} to pin", False
                    if not is_drained:
                        last_err = f"worker drain ({wid}) still has {remaining} in-flight job(s) before worker update"
                    elif target_row.get("draining") is True and target_row.get("drained") is True and type(target_row.get("in_flight_jobs")) is int and target_row["in_flight_jobs"] == 0 and type(target_row.get("active_jobs")) is int and target_row["active_jobs"] == 0 and seen_map[target_worker_id] > req_at:
                        return seen_map, online_ids, None, False
                    else:
                        last_err = f"targeted worker {target_worker_id!r} has not reported a fresh idle post-drain heartbeat before worker update"
        if (rem_s := deadline - float(monotonic())) <= 0:
            return None, set(), last_err, False
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_s))


def _wait_draining_worker_ready(
    status_fn: Callable[..., dict[str, Any]], cp_url: str, token: str, *, wid: str, old_wid: str, new_wid: str,
    target_version: str, drain_resp: Mapping[str, Any], pre_upgrade_seen: Mapping[str, float],
    pre_upgrade_online: Collection[str] | None = None,
    allow_insecure_localhost: bool, deadline: float, sleep: Callable[[float], Any], monotonic: Callable[[], float],
) -> tuple[float | None, float | None, str | None, bool, bool]:
    """Wait while drain is active until upgraded worker reports a fresh idle heartbeat at target_version."""
    if (valid_dl := _finite_float(deadline)) is None:
        return None, None, "invalid non-finite deadline before post-restart verification", False, False
    deadline = valid_dl
    old_base = _finite_float(pre_upgrade_seen.get(old_wid))
    if old_base is None:
        return None, None, f"missing valid pre-upgrade heartbeat baseline for worker {old_wid!r}", False, False
    new_base = _finite_float(pre_upgrade_seen.get(new_wid)) if new_wid in pre_upgrade_seen else None
    if new_wid in pre_upgrade_seen and new_base is None:
        return None, old_base, f"invalid pre-upgrade heartbeat baseline for worker {new_wid!r}", False, False
    req_at, own_err = _validate_drain_ownership(drain_resp, wid)
    if own_err is not None or req_at is None:
        return None, old_base, own_err or "worker drain response missing valid ownership fields", False, False
    min_seen: float = max(v for v in (old_base, new_base, req_at) if v is not None)
    max_old_seen: float = old_base
    if wid != worker_drain.GLOBAL_DRAIN_TARGET and (new_wid != old_wid or wid != old_wid):
        return None, max_old_seen, f"worker drain ({wid}) must cover both {old_wid!r} and {new_wid!r}", False, False
    if new_wid != old_wid:
        if pre_upgrade_online is None or isinstance(pre_upgrade_online, (str, bytes)) or any(not isinstance(x, str) or not x.strip() for x in pre_upgrade_online):
            return None, max_old_seen, "missing or invalid pre_upgrade_online worker collection for rotated worker_id", False, False
        if new_wid in {x.strip() for x in pre_upgrade_online}:
            return None, max_old_seen, f"rotated worker_id {new_wid!r} was already active before upgrade", False, False
    need_barrier, confirmed_drain = True, False
    last_err = f"upgraded worker {new_wid!r} did not report a fresh draining heartbeat at version {target_version} before resume"
    while True:
        if (rem := deadline - float(monotonic())) <= 0:
            return None, max_old_seen, last_err, False, confirmed_drain
        try:
            req_kw = {"timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem), "_deadline": deadline, "_monotonic": monotonic} if status_fn is worker_drain.fetch_worker_status else {}
            st = status_fn(cp_url, token, allow_insecure_localhost=allow_insecure_localhost, **req_kw)
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            confirmed_drain, last_err = False, _scrub(str(exc), token)
        else:
            if float(monotonic()) > deadline:
                return None, max_old_seen, last_err, False, False
            parsed_st = worker_drain._parse_status_snapshot(st) if isinstance(st, Mapping) else None
            if parsed_st is None:
                confirmed_drain, last_err = False, "control-plane /worker/status returned invalid payload after worker restart"
            elif wid not in parsed_st[0] or not worker_drain._marker_matches(parsed_st[0][wid], drain_resp):
                return None, max_old_seen, f"worker drain ({wid}) was cleared or replaced before post-restart verification completed", True, False
            else:
                confirmed_drain = True
                is_drained, _ = worker_drain.is_target_drained(st, worker_id=wid)
                all_rows = [w for w in st["workers"] if isinstance(w, Mapping)]
                old_row = next((w for w in all_rows if new_wid != old_wid and w.get("worker_id") == old_wid), None)
                if old_row is not None and (o_seen := _finite_float(old_row.get("last_seen_at"))) is not None:
                    max_old_seen = max(max_old_seen, o_seen)
                    min_seen = max(min_seen, o_seen)
                old_offline = (new_wid == old_wid) or (old_row is not None and _is_confirmed_offline(old_row) and (o_seen := _finite_float(old_row.get("last_seen_at"))) is not None and o_seen >= max_old_seen)
                target_row = next((w for w in all_rows if w.get("worker_id") == new_wid), None)
                seen = _finite_float(target_row.get("last_seen_at")) if target_row is not None else None
                ready = bool(is_drained and old_offline and target_row is not None and seen is not None and _is_online_row(target_row) and target_row.get("draining") is True and target_row.get("drained") is True and type(target_row.get("in_flight_jobs")) is int and target_row["in_flight_jobs"] == 0 and type(target_row.get("active_jobs")) is int and target_row["active_jobs"] == 0 and _ver_matches(target_row, target_version))
                if not ready:
                    if seen is not None:
                        min_seen = max(min_seen, seen)
                    need_barrier = True
                elif need_barrier:
                    assert seen is not None
                    min_seen = max(min_seen, seen)
                    need_barrier = False
                elif seen is not None and seen > min_seen:
                    return seen, max_old_seen, None, False, True
        if (rem_s := deadline - float(monotonic())) <= 0:
            return None, max_old_seen, last_err, False, confirmed_drain
        sleep(min(worker_drain.DEFAULT_POLL_INTERVAL_SECONDS, rem_s))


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
    """Drain globally with atomic CAS, verify idle baseline, upgrade, verify readiness, resume CAS, and converge."""
    eff_allow_loc = allow_insecure_localhost and ssh_host is None
    norm_cp_url = _validate_cp_url(cp_url, ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
    clean_tok = worker._validate_secret_token(token, worker.WORKER_TOKEN_ENV_KEY)
    wid = worker_drain._validate_worker_id(worker_id)
    if wid != worker_drain.GLOBAL_DRAIN_TARGET:
        raise ValueError(f"upgrade_worker_safely requires global drain ('*'); targeted drain {wid!r} is unsupported across worker restarts")
    clean_requested_by = worker_drain._validate_text(requested_by, name="requested_by", max_len=worker_drain.MAX_REQUESTED_BY_LEN)
    valid_ver = self_update.validate_version(target_version)
    valid_drain_timeout = worker_drain._validate_timeout(drain_timeout, "drain_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    valid_settle_timeout = worker_drain._validate_timeout(settle_timeout, "settle_timeout", allow_zero=False, max_value=worker_drain.MAX_TIMEOUT_SECONDS)
    eff_env = os.environ if env is None else env
    safe_env = {k: v for k, v in eff_env.items() if k != worker.WORKER_TOKEN_ENV_KEY}
    runner = _sanitized_runner(run, safe_env)
    host_label = ssh_host or "local"
    eff_resume = resume_fn or worker_drain.request_worker_resume
    eff_status_fn = status_fn or worker_drain.fetch_worker_status
    eff_upd = worker_update_fn or (lambda **kw: worker_service.run_worker_self_update(version=kw["version"], host=kw["host"], env_file=None, apply=True, run=runner, env=safe_env, home=home))
    drain_reason = f"fleet upgrade to {valid_ver} [{secrets.token_hex(8)}]"
    drain_out, upd_out, resume_out, w_errors = None, None, None, []
    drain_token, d_res, new_wid, pre_upgrade_seen, pre_upgrade_online = None, None, None, {}, set()
    drain_attempted, update_uncertain, drain_uncertain, drain_lost, drain_retained, drain_confirmed_post = False, False, False, False, False, False
    settle_deadline: float | None = None
    obs_deadline: list[float | None] = [None]

    def _obs_status_fn(url: str, tok: str, **kw: Any) -> dict[str, Any]:
        if eff_status_fn is worker_drain.fetch_worker_status and obs_deadline[0] is not None and "_deadline" not in kw:
            if (rem_o := obs_deadline[0] - float(monotonic())) <= 0:
                raise worker_drain.WorkerDrainError("drain_timeout exceeded")
            kw = {**kw, "timeout_seconds": min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem_o), "_deadline": obs_deadline[0], "_monotonic": monotonic}
        st = eff_status_fn(url, tok, **kw)
        if isinstance(st, Mapping):
            for k_w, v_s in _heartbeat_map(st).items():
                pre_upgrade_seen[k_w] = max(pre_upgrade_seen.get(k_w, v_s), v_s)
            for w_row in st.get("workers") or ():
                if isinstance(w_row, Mapping) and not _is_confirmed_offline(w_row) and isinstance(w_id := w_row.get("worker_id"), str) and w_id.strip():
                    pre_upgrade_online.add(w_id.strip())
        return st

    old_wid, pre_err = preflight_worker_host(
        ssh_host=ssh_host, cp_url=norm_cp_url, token=clean_tok, worker_id=wid, target_version=valid_ver,
        explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, check_control_plane=True,
        env_token=env_token, worker_status_fn=worker_status_fn, status_fn=_obs_status_fn, run=runner, env=safe_env, home=home,
    )
    if pre_err is not None:
        w_errors.append(pre_err)
    else:
        drain_deadline = float(monotonic()) + valid_drain_timeout
        obs_deadline[0] = drain_deadline
        try:
            def _record_tok(resp: Mapping[str, Any]) -> None:
                nonlocal drain_token
                if isinstance(dt := resp.get("drain_token"), str) and dt.strip():
                    drain_token = dt.strip()

            try:
                rem_acq = drain_deadline - float(monotonic())
                if rem_acq <= 0:
                    raise worker_drain.WorkerDrainError(f"drain_timeout ({valid_drain_timeout:g}s) exceeded before drain acquisition")
                drain_attempted = True
                use_default_drain = drain_fn is None or drain_fn is worker_drain.drain_and_wait
                if use_default_drain:
                    d_res = worker_drain.request_worker_drain(
                        norm_cp_url, clean_tok, worker_id=wid, reason=drain_reason,
                        requested_by=clean_requested_by, if_not_draining=True,
                        timeout_seconds=min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem_acq),
                        allow_insecure_localhost=eff_allow_loc,
                    )
                else:
                    d_kw: dict[str, Any] = {"worker_id": wid, "reason": drain_reason, "requested_by": clean_requested_by, "if_not_draining": True, "wait": True, "timeout_seconds": rem_acq, "allow_insecure_localhost": eff_allow_loc, "on_acquired": _record_tok}
                    d_res = drain_fn(norm_cp_url, clean_tok, **d_kw)
                prior_tok = drain_token
                if isinstance(d_res, Mapping):
                    _record_tok(d_res)
                resp_tok = d_res.get("drain_token").strip() if isinstance(d_res, Mapping) and isinstance(d_res.get("drain_token"), str) else ""
                if not isinstance(d_res, Mapping) or d_res.get("ok") is not True or d_res.get("draining") is not True or (not use_default_drain and d_res.get("drained") is not True) or not resp_tok or (prior_tok is not None and resp_tok != prior_tok) or drain_token is None or d_res.get("reason") != drain_reason or d_res.get("requested_by") != clean_requested_by or d_res.get("worker_id") != wid:
                    raise worker_drain.WorkerDrainError("worker drain did not complete cleanly")
                if float(monotonic()) >= drain_deadline:
                    raise worker_drain.WorkerDrainError(f"drain_timeout ({valid_drain_timeout:g}s) exceeded during drain acquisition")
                drain_out = {k: d_res[k] for k in ("ok", "worker_id", "draining", "drained", "in_flight_jobs", "waited", "polls", "elapsed_seconds") if k in d_res}
            except worker_drain.WorkerDrainConflictError as exc:
                drain_attempted = False
                w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token)}")
            except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                if isinstance(et := getattr(exc, "drain_token", None), str) and et.strip():
                    drain_token = et.strip()
                w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token, drain_token)}")

            def _check_drain_baseline() -> None:
                nonlocal drain_lost, drain_out, pre_upgrade_seen, pre_upgrade_online
                assert d_res is not None
                prev_old_seen = pre_upgrade_seen.get(old_wid) if old_wid else None
                try:
                    seen_map, online_ids, own_err, lost = _verify_active_drain_and_baseline(_obs_status_fn, norm_cp_url, clean_tok, wid=wid, target_worker_id=old_wid, target_version=valid_ver, explicit_version=explicit_version, drain_resp=d_res, allow_insecure_localhost=eff_allow_loc, deadline=drain_deadline, sleep=sleep, monotonic=monotonic)
                    if lost:
                        drain_lost = True
                    if own_err is not None:
                        w_errors.append(f"drain: {_scrub(own_err, clean_tok, env_token, drain_token)}")
                    elif seen_map is not None:
                        if old_wid and prev_old_seen is not None and seen_map.get(old_wid, -math.inf) < prev_old_seen:
                            w_errors.append(f"drain: targeted worker {old_wid!r} heartbeat regressed during pre-update verification")
                            return
                        for k_w, v_s in seen_map.items():
                            pre_upgrade_seen[k_w] = max(pre_upgrade_seen.get(k_w, v_s), v_s)
                        pre_upgrade_online = pre_upgrade_online | online_ids
                        if drain_out is not None:
                            drain_out = {**drain_out, "drained": True, "in_flight_jobs": 0}
                except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                    w_errors.append(f"drain: {_scrub(str(exc), clean_tok, env_token, drain_token)}")

            if not w_errors and d_res is not None:
                _check_drain_baseline()

            if not w_errors:
                if float(monotonic()) >= drain_deadline:
                    w_errors.append(f"drain: drain_timeout ({valid_drain_timeout:g}s) exceeded before post-drain host check")
                else:
                    post_wid, post_err = preflight_worker_host(
                        ssh_host=ssh_host, cp_url=norm_cp_url, token=clean_tok, worker_id=wid, target_version=valid_ver,
                        explicit_version=explicit_version, allow_insecure_localhost=allow_insecure_localhost, check_control_plane=True,
                        check_active_drains=False, env_token=env_token, worker_status_fn=worker_status_fn, status_fn=_obs_status_fn,
                        run=runner, env=safe_env, home=home, deadline=drain_deadline, monotonic=monotonic,
                    )
                    if post_err is not None:
                        w_errors.append(post_err)
                    elif post_wid != old_wid:
                        w_errors.append(f"worker_id changed during drain from {old_wid!r} to {post_wid!r}; aborting before update")
                    elif float(monotonic()) >= drain_deadline:
                        w_errors.append(f"drain: drain_timeout ({valid_drain_timeout:g}s) exceeded during post-drain host check")

            if not w_errors and d_res is not None:
                _check_drain_baseline()

            if not w_errors and float(monotonic()) >= drain_deadline:
                w_errors.append(f"drain: drain_timeout ({valid_drain_timeout:g}s) exceeded before worker update")

            if not w_errors:
                try:
                    update_uncertain = True
                    u_res = eff_upd(version=valid_ver, host=ssh_host, apply=True)
                    rst = u_res.get("restart") if isinstance(u_res, Mapping) else None
                    svc = u_res.get("service") if isinstance(u_res, Mapping) else None
                    if not isinstance(u_res, Mapping) or u_res.get("ok") is not True:
                        u_err = _scrub(str((u_res.get("error") if isinstance(u_res, Mapping) else None) or "worker self-update failed"), clean_tok, env_token, drain_token)
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    elif not isinstance(rst, Mapping) or rst.get("ok") is not True or rst.get("restarted") is not True:
                        u_err = "worker self-update did not verify a daemon restart (restart.restarted!=true)"
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    elif not isinstance(svc, Mapping) or svc.get("ok") is not True or svc.get("healthy") is not True or svc.get("running") is not True or not _ver_matches(svc, valid_ver):
                        u_err = f"worker runtime verification failed after restart (expected healthy running v{valid_ver})"
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    elif svc.get("control_plane_url_conflict") or svc.get("control_plane_auth_ready") is not True:
                        u_err = "worker post-restart control-plane configuration is not auth-ready or has a URL conflict"
                        upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                    else:
                        try:
                            post_cp = _validate_cp_url(str(svc.get("control_plane_url") or ""), ssh_host=ssh_host, allow_insecure_localhost=allow_insecure_localhost)
                        except (worker_drain.WorkerDrainError, worker.WorkerError, ValueError):
                            post_cp = None
                        raw_sw = svc.get("worker_id")
                        try:
                            cand_wid: str | None = worker_drain._validate_worker_id(raw_sw.strip() if isinstance(raw_sw, str) else raw_sw)
                        except worker_drain.WorkerDrainError:
                            cand_wid = None
                        if post_cp != norm_cp_url:
                            u_err = f"worker post-restart control-plane URL mismatch (expected {norm_cp_url})"
                            upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                        elif cand_wid is None or cand_wid == worker_drain.GLOBAL_DRAIN_TARGET:
                            u_err = "worker self-update did not report a valid post-restart worker_id"
                            upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                        elif old_wid and cand_wid != old_wid and cand_wid in pre_upgrade_online:
                            u_err = f"rotated worker_id {cand_wid!r} was already active on another worker before upgrade"
                            upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                        else:
                            settle_deadline = float(monotonic()) + valid_settle_timeout
                            assert old_wid is not None and d_res is not None
                            ready_seen, obs_old_seen, ready_err, lost_post, drain_confirmed_post = _wait_draining_worker_ready(eff_status_fn, norm_cp_url, clean_tok, wid=wid, old_wid=old_wid, new_wid=cand_wid, target_version=valid_ver, drain_resp=d_res, pre_upgrade_seen=pre_upgrade_seen, pre_upgrade_online=pre_upgrade_online, allow_insecure_localhost=eff_allow_loc, deadline=settle_deadline, sleep=sleep, monotonic=monotonic)
                            if lost_post:
                                drain_lost = True
                            if obs_old_seen is not None:
                                pre_upgrade_seen[old_wid] = max(pre_upgrade_seen.get(old_wid, obs_old_seen), obs_old_seen)
                            if ready_err is not None or ready_seen is None:
                                u_err = _scrub(ready_err or "upgraded worker failed pre-resume draining verification", clean_tok, env_token, drain_token)
                                upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
                            else:
                                pre_upgrade_seen[cand_wid] = max(pre_upgrade_seen.get(cand_wid, ready_seen), ready_seen)
                                update_uncertain = False
                                raw_st, raw_bv = u_res.get("status"), u_res.get("before_version")
                                safe_st = _scrub(raw_st.strip(), clean_tok, env_token, drain_token) if isinstance(raw_st, str) and raw_st.strip() else "updated"
                                safe_bv = doctor_fleet._norm_ver(raw_bv) if isinstance(raw_bv, str) else None
                                upd_out = {"ok": True, "status": safe_st, "host": host_label, **({"before_version": safe_bv} if safe_bv else {}), "after_version": valid_ver}
                                new_wid = cand_wid
                except (worker_service.WorkerServiceError, runners.RunnerError, ValueError, OSError, subprocess.SubprocessError) as exc:
                    u_err = _scrub(str(exc), clean_tok, env_token, drain_token)
                    upd_out, w_errors = {"ok": False, "status": "error", "error": u_err}, [*w_errors, f"self_update: {u_err}"]
        finally:
            if drain_lost:
                r_msg = "drain ownership was already lost (cleared or replaced by another operator); skipping resume"
                resume_out, w_errors = {"ok": False, "skipped": True, "drain_lost": True, "drain_retained": False, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
            elif update_uncertain:
                if drain_confirmed_post:
                    drain_retained = True
                    r_msg = "worker self-update did not verify a clean restart and runtime; leaving confirmed drain active until worker host is verified"
                    resume_out, w_errors = {"ok": False, "skipped": True, "drain_retained": True, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                else:
                    drain_uncertain = True
                    r_msg = "worker self-update did not verify a clean restart and runtime, and current drain ownership is unverified; skipping resume"
                    resume_out, w_errors = {"ok": False, "skipped": True, "drain_uncertain": True, "drain_retained": False, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
            elif drain_token is None and drain_attempted:
                drain_uncertain = True
                r_msg = "drain acquisition was ambiguous (no drain_token); skipping resume to preserve drain ownership"
                resume_out, w_errors = {"ok": False, "skipped": True, "drain_uncertain": True, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
            elif drain_token is not None:
                rem_res = (settle_deadline - float(monotonic())) if settle_deadline is not None else None
                if rem_res is not None and rem_res <= 0:
                    drain_retained, drain_uncertain = drain_confirmed_post, not drain_confirmed_post
                    r_msg = f"settle_timeout ({valid_settle_timeout:g}s) exceeded before worker resume"
                    resume_out, w_errors = {"ok": False, "skipped": True, **({"drain_retained": True} if drain_retained else {"drain_uncertain": True, "drain_retained": False}), "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                else:
                    try:
                        r_kw: dict[str, Any] = {"worker_id": wid, "expected_drain_token": drain_token, "expected_reason": drain_reason, "expected_requested_by": clean_requested_by, "allow_insecure_localhost": eff_allow_loc}
                        if rem_res is not None and eff_resume is worker_drain.request_worker_resume:
                            r_kw["timeout_seconds"] = min(worker_drain.DEFAULT_REQUEST_TIMEOUT_SECONDS, rem_res)
                        r_res = eff_resume(norm_cp_url, clean_tok, **r_kw)
                        if not isinstance(r_res, Mapping) or r_res.get("ok") is not True or r_res.get("worker_id") != wid or r_res.get("draining") is not False:
                            still_dr = isinstance(r_res, Mapping) and r_res.get("ok") is True and r_res.get("worker_id") == wid and r_res.get("draining") is True
                            if still_dr:
                                drain_retained = True
                            else:
                                drain_uncertain = True
                            r_msg = "worker is still draining after resume" if still_dr else "control-plane returned invalid resume response"
                            resume_out, w_errors = {"ok": False, **({"drain_retained": True} if still_dr else {"drain_uncertain": True}), "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                        else:
                            resume_out = {k: r_res[k] for k in ("ok", "worker_id", "draining", "in_flight_jobs") if k in r_res}
                    except worker_drain.WorkerDrainConflictError:
                        drain_lost = True
                        r_msg = "drain was already cleared or replaced by another operator"
                        resume_out, w_errors = {"ok": False, "conflict": True, "drain_lost": True, "drain_retained": False, "error": r_msg}, [*w_errors, f"resume: {r_msg}"]
                    except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
                        drain_uncertain = True
                        r_err = _scrub(str(exc), clean_tok, env_token, drain_token)
                        resume_out, w_errors = {"ok": False, "drain_uncertain": True, "error": r_err}, [*w_errors, f"resume: {r_err}"]

    if not w_errors:
        rem_wait = (settle_deadline if settle_deadline is not None else float(monotonic()) + valid_settle_timeout) - float(monotonic())
        try:
            converged = rem_wait > 0 and wait_worker_converged(eff_status_fn, norm_cp_url, clean_tok, wid=wid, old_wid=old_wid, expected_wid=new_wid, target_version=valid_ver, pre_upgrade_seen=pre_upgrade_seen, pre_upgrade_online=pre_upgrade_online, allow_insecure_localhost=eff_allow_loc, timeout_seconds=rem_wait, sleep=sleep, monotonic=monotonic)
        except (worker_drain.WorkerDrainError, ValueError, OSError, runners.RunnerError) as exc:
            w_errors.append(f"convergence: {_scrub(str(exc), clean_tok, env_token, drain_token)}")
        else:
            if not converged:
                w_errors.append(f"convergence: worker did not report a fresh online heartbeat at version {valid_ver} within {valid_settle_timeout:g}s")

    w_ok = not w_errors
    return {"step": "worker", "ok": w_ok, "status": "updated" if w_ok else "error", "host": host_label, "worker_id": wid, "control_plane_url": norm_cp_url, "drain": drain_out, "self_update": upd_out, "resume": resume_out, **({"drain_uncertain": True} if drain_uncertain else {}), **({"drain_lost": True, "drain_retained": False} if drain_lost else ({"drain_retained": True} if drain_retained else {})), **({"error": "; ".join(w_errors)} if w_errors else {})}
