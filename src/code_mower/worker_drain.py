"""Control-plane client for draining and resuming audit workers."""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import error as urlerror, request as urlrequest

from . import __version__, worker

MAX_RESPONSE_BYTES = 128 * 1024
WORKER_STATUS_SCHEMA = "code_mower.workerStatus.v1"
GLOBAL_DRAIN_TARGET = "*"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 120.0
DEFAULT_POLL_INTERVAL_SECONDS = 2.0
MAX_REASON_LEN = 256
MAX_REQUESTED_BY_LEN = 128
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_PRINTABLE_ASCII_RE = re.compile(r"^[ -~]+\Z")


class WorkerDrainError(RuntimeError):
    """Raised when a worker drain/resume control-plane operation fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _validate_worker_id(raw: Any) -> str:
    if not isinstance(raw, str):
        raise WorkerDrainError("worker_id must be a string")
    if raw == GLOBAL_DRAIN_TARGET:
        return GLOBAL_DRAIN_TARGET
    if _WORKER_ID_RE.fullmatch(raw) is None or ".." in raw:
        raise WorkerDrainError(f"invalid worker_id: {raw!r}")
    return raw


def _validate_text(raw: Any, *, name: str, max_len: int) -> str:
    if not isinstance(raw, str) or len(raw) > max_len:
        raise WorkerDrainError(f"invalid {name}: must be printable ASCII <= {max_len} chars")
    if raw and (raw != raw.strip() or _PRINTABLE_ASCII_RE.fullmatch(raw) is None):
        raise WorkerDrainError(f"invalid {name}: must be trimmed printable ASCII")
    return raw


def _validate_timeout(raw: Any, name: str, *, allow_zero: bool) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise WorkerDrainError(f"{name} must be a finite number")
    val = float(raw)
    if not math.isfinite(val) or (val < 0.0 if allow_zero else val <= 0.0):
        raise WorkerDrainError(f"{name} must be finite and {'>= 0' if allow_zero else '> 0'}")
    return val


def _non_neg_int(val: Any) -> int | None:
    return val if type(val) is int and val >= 0 else None


def _parse_strict_json_dict(raw: bytes, *, context: str) -> dict[str, Any]:
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WorkerDrainError(f"{context} response exceeded {MAX_RESPONSE_BYTES} bytes")

    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in pairs:
            if key in out:
                raise ValueError("duplicate field")
            out[key] = val
        return out

    def _reject_constant(_val: str) -> Any:
        raise ValueError("non-finite JSON constant")

    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WorkerDrainError(f"{context} returned invalid JSON") from None
    if not isinstance(parsed, dict):
        raise WorkerDrainError(f"{context} returned non-object JSON")
    return parsed


def _control_plane_request(
    control_plane_url: str, token: str, *, method: str, endpoint: str,
    payload: Mapping[str, Any] | None = None, timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
) -> dict[str, Any]:
    try:
        base_url = worker._validate_control_plane_url(control_plane_url, allow_insecure_localhost=allow_insecure_localhost)
        clean_token = worker._validate_secret_token(token, worker.WORKER_TOKEN_ENV_KEY)
    except (worker.WorkerError, ValueError) as exc:
        raise WorkerDrainError(worker._redact_secret(str(exc), token)) from None
    valid_timeout = _validate_timeout(timeout_seconds, "timeout_seconds", allow_zero=False)
    headers = {"Authorization": f"Bearer {clean_token}", "Accept": "application/json", "User-Agent": f"code-mower-worker/{__version__}"}
    raw_body: bytes | None = None
    if payload is not None:
        raw_body = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))
    req = urlrequest.Request(f"{base_url}{endpoint}", data=raw_body, method=method, headers=headers)
    http_opener = urlrequest.build_opener(worker._NoRedirectHandler()) if opener is None else opener
    context = f"control-plane {method} {endpoint}"
    try:
        with http_opener.open(req, timeout=valid_timeout) as resp:
            status_val = getattr(resp, "status", None)
            if status_val is None and callable(getattr(resp, "getcode", None)):
                status_val = resp.getcode()
            if status_val is not None and (isinstance(status_val, bool) or not isinstance(status_val, int)):
                raise WorkerDrainError(f"{context} returned invalid HTTP status")
            status = 200 if status_val is None else status_val
            if 300 <= status < 400:
                raise WorkerDrainError(f"{context} unexpected redirect (HTTP {status})", status_code=status)
            if status != 200:
                raise WorkerDrainError(f"{context} failed with HTTP {status}", status_code=status)
            raw_resp = resp.read(MAX_RESPONSE_BYTES + 1)
    except WorkerDrainError:
        raise
    except worker.WorkerControlPlaneError as exc:
        raise WorkerDrainError(f"{context} unexpected redirect (HTTP {exc.status_code})", status_code=exc.status_code) from None
    except urlerror.HTTPError as exc:
        code = int(exc.code)
        with suppress(Exception):
            exc.close()
        detail = f"unexpected redirect (HTTP {code})" if 300 <= code < 400 else f"failed with HTTP {code}"
        raise WorkerDrainError(f"{context} {detail}", status_code=code) from None
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        raise WorkerDrainError(f"{context} failed: {type(exc).__name__}") from None
    if not isinstance(raw_resp, (bytes, bytearray)):
        raise WorkerDrainError(f"{context} returned unreadable response body")
    return _parse_strict_json_dict(bytes(raw_resp), context=context)


def request_worker_drain(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET, reason: str = "",
    requested_by: str = "operator", timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
) -> dict[str, Any]:
    """Send POST /worker/drain for global ('*') or a specific worker_id."""
    wid = _validate_worker_id(worker_id)
    clean_reason = _validate_text(reason, name="reason", max_len=MAX_REASON_LEN)
    clean_by = _validate_text(requested_by, name="requested_by", max_len=MAX_REQUESTED_BY_LEN)
    resp = _control_plane_request(
        control_plane_url, token, method="POST", endpoint="/worker/drain",
        payload={"worker_id": wid, "reason": clean_reason, "requested_by": clean_by},
        timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener,
    )
    in_flight, drained = _non_neg_int(resp.get("in_flight_jobs")), resp.get("drained")
    resp_reason, resp_by, resp_at = resp.get("reason"), resp.get("requested_by"), resp.get("requested_at")
    try:
        valid_reason = _validate_text(resp_reason, name="reason", max_len=MAX_REASON_LEN)
        valid_by = _validate_text(resp_by, name="requested_by", max_len=MAX_REQUESTED_BY_LEN)
        valid_at = _validate_timeout(resp_at, "requested_at", allow_zero=True)
    except WorkerDrainError:
        raise WorkerDrainError("control-plane POST /worker/drain returned invalid response payload") from None
    if resp.get("ok") is not True or resp.get("worker_id") != wid or resp.get("draining") is not True or in_flight is None or type(drained) is not bool or drained != (in_flight == 0):
        raise WorkerDrainError("control-plane POST /worker/drain returned invalid response payload")
    return {"ok": True, "worker_id": wid, "draining": True, "reason": valid_reason, "requested_at": valid_at, "requested_by": valid_by, "in_flight_jobs": in_flight, "drained": drained}


def request_worker_resume(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET,
    timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS, allow_insecure_localhost: bool = False,
    opener: Any = None,
) -> dict[str, Any]:
    """Send POST /worker/resume for global ('*') or a specific worker_id."""
    wid = _validate_worker_id(worker_id)
    resp = _control_plane_request(
        control_plane_url, token, method="POST", endpoint="/worker/resume", payload={"worker_id": wid},
        timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener,
    )
    in_flight = _non_neg_int(resp.get("in_flight_jobs"))
    if resp.get("ok") is not True or resp.get("worker_id") != wid or type(resp.get("draining")) is not bool or in_flight is None:
        raise WorkerDrainError("control-plane POST /worker/resume returned invalid response payload")
    return {"ok": True, "worker_id": wid, "draining": resp["draining"], "in_flight_jobs": in_flight}


def fetch_worker_status(
    control_plane_url: str, token: str, *, timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
) -> dict[str, Any]:
    """Fetch and validate GET /worker/status."""
    resp = _control_plane_request(
        control_plane_url, token, method="GET", endpoint="/worker/status",
        timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener,
    )
    if (
        resp.get("schema") != WORKER_STATUS_SCHEMA or not isinstance(resp.get("workers"), list)
        or not isinstance(resp.get("draining_workers"), list) or type(resp.get("draining")) is not bool
        or type(resp.get("global_draining")) is not bool or _non_neg_int(resp.get("in_flight_jobs")) is None
        or type(resp.get("drained")) is not bool
    ):
        raise WorkerDrainError("control-plane GET /worker/status returned invalid response payload")
    return resp


def _marker_ids(raw: Any) -> set[str] | None:
    if not isinstance(raw, list) or not all(isinstance(d, Mapping) and isinstance(d.get("worker_id"), str) for d in raw):
        return None
    return {d["worker_id"] for d in raw}


def _parse_workers(raw: Any) -> list[tuple[str, int, bool, bool]] | None:
    if not isinstance(raw, list):
        return None
    out: list[tuple[str, int, bool, bool]] = []
    for item in raw:
        if not isinstance(item, Mapping) or not isinstance(wid := item.get("worker_id"), str) or not wid:
            return None
        inf, dr, dn = _non_neg_int(item.get("in_flight_jobs")), item.get("draining"), item.get("drained")
        if inf is None or type(dr) is not bool or type(dn) is not bool:
            return None
        out.append((wid, inf, dr, dn))
    return out


def is_target_drained(status_payload: Mapping[str, Any], *, worker_id: str = GLOBAL_DRAIN_TARGET) -> tuple[bool, int]:
    """Return (drained, in_flight_jobs) for '*' or a specific worker_id, failing closed."""
    wid = _validate_worker_id(worker_id)
    if not isinstance(status_payload, Mapping) or status_payload.get("schema", WORKER_STATUS_SCHEMA) != WORKER_STATUS_SCHEMA:
        return False, 0
    markers = _marker_ids(status_payload["draining_workers"]) if "draining_workers" in status_payload else None
    if "draining_workers" in status_payload and markers is None:
        return False, 0
    top_ok = status_payload.get("draining", True) is True
    parsed_workers = _parse_workers(status_payload["workers"]) if "workers" in status_payload else None
    if "workers" in status_payload and parsed_workers is None:
        return False, 0
    if wid == GLOBAL_DRAIN_TARGET:
        in_flight = _non_neg_int(status_payload.get("in_flight_jobs"))
        if in_flight is None:
            return False, 0
        w_list = parsed_workers or []
        all_w_drained = all(w_inf == 0 and w_dr and w_dn for _, w_inf, w_dr, w_dn in w_list)
        ok = top_ok and status_payload.get("global_draining") is True and status_payload.get("drained") is True and in_flight == 0 and (markers is None or GLOBAL_DRAIN_TARGET in markers) and all_w_drained
        return ok, max([in_flight, *(w_inf for _, w_inf, _, _ in w_list)])
    if parsed_workers is None:
        return False, 0
    matches = [w for w in parsed_workers if w[0] == wid]
    if len(matches) > 1:
        return False, 0
    if len(matches) == 1:
        _, w_inf, w_dr, w_dn = matches[0]
        ok = w_dr and w_dn and w_inf == 0 and top_ok and (markers is None or bool(markers & {wid, GLOBAL_DRAIN_TARGET}))
        return ok, w_inf
    g_inf = _non_neg_int(status_payload.get("in_flight_jobs"))
    if markers is None or g_inf is None:
        return False, 0
    max_inf = max([g_inf, *(w_inf for _, w_inf, _, _ in parsed_workers)])
    marked = wid in markers or (GLOBAL_DRAIN_TARGET in markers and status_payload.get("global_draining") is not False)
    return (marked and top_ok and max_inf == 0), max_inf


def drain_and_wait(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET, reason: str = "",
    requested_by: str = "operator", wait: bool = True, timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS, request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Request worker drain and optionally wait until target reports 0 in-flight jobs."""
    if type(wait) is not bool:
        raise WorkerDrainError("wait must be a boolean")
    wait_timeout = _validate_timeout(timeout_seconds, "timeout_seconds", allow_zero=True)
    poll_interval = _validate_timeout(poll_interval_seconds, "poll_interval_seconds", allow_zero=False)
    req_timeout = _validate_timeout(request_timeout_seconds, "request_timeout_seconds", allow_zero=False)
    drain_resp = request_worker_drain(
        control_plane_url, token, worker_id=worker_id, reason=reason, requested_by=requested_by,
        timeout_seconds=req_timeout, allow_insecure_localhost=allow_insecure_localhost, opener=opener,
    )
    wid = drain_resp["worker_id"]
    base: dict[str, Any] = {**drain_resp, "waited": False, "polls": 0, "elapsed_seconds": 0.0}
    if not wait or drain_resp["drained"]:
        return base
    started, polls, remaining = float(monotonic()), 0, int(drain_resp["in_flight_jobs"])
    deadline = started + wait_timeout

    def _timeout_err() -> WorkerDrainError:
        return WorkerDrainError(f"timed out after {wait_timeout:g}s waiting for worker drain ({wid}); {remaining} in-flight job(s) remaining")

    while True:
        rem = deadline - float(monotonic())
        if rem <= 0:
            raise _timeout_err()
        sleep(min(poll_interval, rem))
        rem_after = deadline - float(monotonic())
        if rem_after <= 0:
            raise _timeout_err()
        status = fetch_worker_status(control_plane_url, token, timeout_seconds=min(req_timeout, rem_after), allow_insecure_localhost=allow_insecure_localhost, opener=opener)
        polls += 1
        is_drained, remaining = is_target_drained(status, worker_id=wid)
        now_after = float(monotonic())
        if now_after > deadline:
            raise _timeout_err()
        markers = _marker_ids(status.get("draining_workers"))
        if markers is None:
            raise WorkerDrainError("control-plane GET /worker/status returned invalid draining_workers")
        if wid not in markers:
            raise WorkerDrainError(f"worker drain ({wid}) was cleared before draining completed; {remaining} in-flight job(s) remaining")
        if is_drained:
            return {**base, "drained": True, "in_flight_jobs": 0, "waited": True, "polls": polls, "elapsed_seconds": round(max(0.0, now_after - started), 3)}


def resolve_drain_connection(
    *, control_plane_url: str | None = None, env_file: str | Path | None = None,
    env: Mapping[str, str] | None = None, home: Path | None = None, allow_insecure_localhost: bool = False,
) -> tuple[str, str]:
    """Resolve (control_plane_url, worker_token) from worker.env, env vars, or fleet.json."""
    from . import worker_service

    if control_plane_url is not None and (not isinstance(control_plane_url, str) or not control_plane_url.strip()):
        raise WorkerDrainError("control-plane URL must be a valid non-empty URL")
    eff_env = os.environ if env is None else env
    raw_env_token = str(eff_env.get(worker.WORKER_TOKEN_ENV_KEY, "")).strip()
    parsed_env: dict[str, str] = {}
    try:
        base_home = worker_service._home(home, env)
        target_env = worker_service._env_path(env_file, home=base_home)
        if env_file is not None or os.path.lexists(target_env):
            parsed_env = worker.load_worker_env(target_env, env=eff_env, require_token=True)
        else:
            if not raw_env_token:
                raise WorkerDrainError(f"missing required {worker.WORKER_TOKEN_ENV_KEY} in {target_env} or environment")
            parsed_env = {worker.WORKER_TOKEN_ENV_KEY: worker._validate_secret_token(raw_env_token, worker.WORKER_TOKEN_ENV_KEY)}
        resolved_url = worker_service._resolve_control_plane_url(
            control_plane_url, existing_env=parsed_env, env=eff_env, home=base_home, allow_insecure_localhost=allow_insecure_localhost,
        )
    except (worker.WorkerError, worker_service.WorkerServiceError, ValueError) as exc:
        raise WorkerDrainError(worker._redact_secret(str(exc), raw_env_token, parsed_env.get(worker.WORKER_TOKEN_ENV_KEY))) from None
    if resolved_url is None:
        raise WorkerDrainError("control-plane URL is required (pass --control-plane-url or set CODE_MOWER_CLOUD_GATE_URL)")
    return resolved_url, parsed_env[worker.WORKER_TOKEN_ENV_KEY]
