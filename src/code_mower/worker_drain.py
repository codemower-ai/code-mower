"""Control-plane client for draining and resuming audit workers."""
from __future__ import annotations

import http.client, io, json, math, os, re, socket, threading, time  # noqa: E401
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import error as urlerror, request as urlrequest

from . import __version__, worker

MAX_RESPONSE_BYTES, WORKER_STATUS_SCHEMA, GLOBAL_DRAIN_TARGET = worker.MAX_RESPONSE_BYTES, "code_mower.workerStatus.v1", "*"
DEFAULT_REQUEST_TIMEOUT_SECONDS, DEFAULT_WAIT_TIMEOUT_SECONDS, DEFAULT_POLL_INTERVAL_SECONDS = 15.0, 120.0, 2.0
MAX_TIMEOUT_SECONDS, MAX_REASON_LEN, MAX_REQUESTED_BY_LEN = 86_400.0, 256, 128
_PRINTABLE_ASCII_RE, _DRAIN_TOKEN_RE, _DRAIN_ID_RE = re.compile(r"^[ -~]+\Z"), re.compile(r"^[A-Za-z0-9._-]{1,128}\Z"), re.compile(r"^[0-9a-f]{16}\Z")

class WorkerDrainError(RuntimeError):
    """Raised when a worker drain/resume control-plane operation fails."""
    def __init__(self, message: str, *, status_code: int | None = None, drain_token: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.drain_token = drain_token

class WorkerDrainConflictError(WorkerDrainError):
    """Raised when a control-plane drain/resume CAS precondition fails (HTTP 409)."""

def _validate_worker_id(raw: Any) -> str:
    if isinstance(raw, str) and (raw == GLOBAL_DRAIN_TARGET or (worker._WORKER_ID_RE.fullmatch(raw) is not None and ".." not in raw)):
        return raw
    raise WorkerDrainError(f"invalid worker_id: {raw!r}")

def _validate_text(raw: Any, *, name: str, max_len: int) -> str:
    if not isinstance(raw, str) or len(raw) > max_len or (raw and (raw != raw.strip() or _PRINTABLE_ASCII_RE.fullmatch(raw) is None)):
        raise WorkerDrainError(f"invalid {name}: must be trimmed printable ASCII <= {max_len} chars")
    return raw

def _validate_drain_token(raw: Any, *, name: str) -> str:
    if not isinstance(raw, str) or _DRAIN_TOKEN_RE.fullmatch(raw) is None:
        raise WorkerDrainError(f"invalid {name}: must be 1..128 safe ASCII token chars")
    return raw

def _validate_drain_id(raw: Any, *, allow_empty: bool = False) -> str:
    if isinstance(raw, str) and ((allow_empty and raw == "") or _DRAIN_ID_RE.fullmatch(raw) is not None):
        return raw
    raise WorkerDrainError("invalid drain_id: must be 16 lowercase hex chars")

def _validate_timeout(raw: Any, name: str, *, allow_zero: bool, max_value: float | None = None) -> float:
    try:
        val = float(raw) if not isinstance(raw, bool) and isinstance(raw, (int, float)) else math.nan
    except OverflowError:
        val = math.nan
    if not math.isfinite(val) or (val < 0.0 if allow_zero else val <= 0.0) or (max_value is not None and val > max_value):
        raise WorkerDrainError(f"{name} must be finite and within supported bounds")
    return val

def _non_neg_int(val: Any) -> int | None:
    return val if type(val) is int and val >= 0 else None

def _parse_strict_json_dict(raw: bytes, *, context: str) -> dict[str, Any]:
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WorkerDrainError(f"{context} response exceeded {MAX_RESPONSE_BYTES} bytes")
    def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate field")
            out[k] = v
        return out
    def _reject_const(_val: str) -> Any:
        raise ValueError("non-finite JSON constant")
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_reject_const)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WorkerDrainError(f"{context} returned invalid JSON") from None
    if not isinstance(parsed, dict):
        raise WorkerDrainError(f"{context} returned non-object JSON")
    return parsed

def _http_status_error(context: str, code: int, *, conflict_on_409: bool = False) -> WorkerDrainError:
    if conflict_on_409 and code == 409:
        return WorkerDrainConflictError(f"{context} failed with HTTP 409 (drain conflict)", status_code=409)
    detail = f"unexpected redirect (HTTP {code})" if 300 <= code < 400 else f"failed with HTTP {code}"
    return WorkerDrainError(f"{context} {detail}", status_code=code)

def _validate_base_url(url: str, *, allow_insecure_localhost: bool) -> str:
    base_url = worker._validate_control_plane_url(url, allow_insecure_localhost=allow_insecure_localhost)
    if "?" in base_url or "#" in base_url:
        raise WorkerDrainError("control-plane URL must not include query or fragment delimiters")
    return base_url

def _expected_content_length(resp: Any, *, context: str) -> int | None:
    hdrs = getattr(resp, "headers", None)
    vals = hdrs.get_all("Content-Length") if callable(getattr(hdrs, "get_all", None)) else ([v] if callable(getattr(hdrs, "get", None)) and (v := hdrs.get("Content-Length")) is not None else None)
    if not vals:
        return None
    cleaned = [v.strip() for v in vals if isinstance(v, str) and v.strip().isascii() and v.strip().isdigit()]
    if len(cleaned) != len(vals) or len(set(cleaned)) != 1:
        raise WorkerDrainError(f"{context} returned invalid Content-Length")
    if (expected := int(cleaned[0])) > MAX_RESPONSE_BYTES:
        raise WorkerDrainError(f"{context} response exceeded {MAX_RESPONSE_BYTES} bytes")
    return expected

def _read_response_body(resp: Any, *, context: str, deadline: float, monotonic: Callable[[], float]) -> bytes:
    expected_len = _expected_content_length(resp, context=context)
    buf, sock = bytearray(), getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    read_chunk = resp.read1 if callable(getattr(resp, "read1", None)) else resp.read
    while True:
        if (rem := deadline - float(monotonic())) <= 0:
            raise WorkerDrainError(f"{context} timed out")
        if callable(getattr(sock, "settimeout", None)):
            with suppress(OSError):
                sock.settimeout(rem)
        chunk = read_chunk(min(65_536, MAX_RESPONSE_BYTES + 1 - len(buf)))
        if not isinstance(chunk, (bytes, bytearray)):
            raise WorkerDrainError(f"{context} returned unreadable response body")
        if float(monotonic()) > deadline:
            raise WorkerDrainError(f"{context} timed out")
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > MAX_RESPONSE_BYTES:
            raise WorkerDrainError(f"{context} response exceeded {MAX_RESPONSE_BYTES} bytes")
    rem_len = getattr(resp, "length", None)
    if (expected_len is not None and len(buf) != expected_len) or (type(rem_len) is int and rem_len > 0):
        raise WorkerDrainError(f"{context} returned incomplete response body")
    return bytes(buf)

class _DeadlineRawIO(io.RawIOBase):
    def __init__(self, raw: Any, sock: Any, deadline: float, monotonic: Callable[[], float]) -> None:
        self._raw, self._sock, self._deadline, self._monotonic = raw, sock, deadline, monotonic
    def readable(self) -> bool: return True  # noqa: E704
    def readinto(self, b: Any) -> int:
        if (rem := self._deadline - float(self._monotonic())) <= 0:
            raise TimeoutError("deadline exceeded")
        if callable(getattr(self._sock, "settimeout", None)):
            with suppress(OSError):
                self._sock.settimeout(rem)
        n = self._raw.readinto(b)
        if float(self._monotonic()) > self._deadline:
            raise TimeoutError("deadline exceeded")
        return 0 if n is None else int(n)
    def close(self) -> None:
        try: super().close()  # noqa: E701
        finally: self._raw.close()  # noqa: E701

def _resolve_addrinfo(host: str, port: int, timeout: float) -> list[Any]:
    out: list[tuple[bool, Any]] = []
    def _lookup() -> None:
        try: out.append((True, socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)))  # noqa: E701
        except BaseException as exc: out.append((False, exc))  # noqa: E701
    t = threading.Thread(target=_lookup, daemon=True)
    t.start(); t.join(timeout)  # noqa: E702
    if not out: raise TimeoutError("deadline exceeded")  # noqa: E701
    if not out[0][0]: raise out[0][1]  # noqa: E701
    return out[0][1]

def _build_deadline_opener(deadline: float, monotonic: Callable[[], float], *, disable_proxies: bool = False) -> urlrequest.OpenerDirector:
    def _rem(cur: Any) -> float:
        if (rem := deadline - float(monotonic())) <= 0:
            raise TimeoutError("deadline exceeded")
        return min(float(cur), rem) if isinstance(cur, (int, float)) else rem
    def _connect(self: Any, *, tls: bool) -> None:
        self.timeout, last_err = _rem(self.timeout), None
        for af, st, pr, _, sa in _resolve_addrinfo(self.host, self.port, self.timeout):
            rem, sock = _rem(self.timeout), None
            try:
                sock = socket.socket(af, st, pr)
                sock.settimeout(rem)
                if self.source_address: sock.bind(self.source_address)  # noqa: E701
                sock.connect(sa); self.sock = sock; break  # noqa: E702
            except OSError as exc:
                if sock is not None: sock.close()  # noqa: E701
                if isinstance(exc, TimeoutError) and float(monotonic()) >= deadline: raise  # noqa: E701
                last_err = exc
        else: raise last_err or OSError("getaddrinfo returned no addresses")  # noqa: E701
        try:
            if self._tunnel_host: self.sock.settimeout(_rem(self.timeout)); self._tunnel()  # noqa: E701, E702
            if tls: self.sock.settimeout(_rem(self.timeout)); self.sock = self._context.wrap_socket(self.sock, server_hostname=self._tunnel_host or self.host)  # noqa: E701, E702
            self.sock.settimeout(_rem(self.timeout))
        except BaseException:
            self.close(); raise  # noqa: E702
    class _Resp(http.client.HTTPResponse):
        def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
            super().__init__(sock, *args, **kwargs)
            self.fp = io.BufferedReader(_DeadlineRawIO(self.fp.detach(), sock, deadline, monotonic))
    http_conn = type("_DeadlineHTTPConn", (http.client.HTTPConnection,), {"response_class": _Resp, "connect": lambda self: _connect(self, tls=False)})
    https_conn = type("_DeadlineHTTPSConn", (http.client.HTTPSConnection,), {"response_class": _Resp, "connect": lambda self: _connect(self, tls=True)})
    http_h = type("_DeadlineHTTPHandler", (urlrequest.HTTPHandler,), {"http_open": lambda self, req: self.do_open(http_conn, req)})
    https_h = type("_DeadlineHTTPSHandler", (urlrequest.HTTPSHandler,), {"https_open": lambda self, req: self.do_open(https_conn, req, context=self._context)})
    return urlrequest.build_opener(http_h(), https_h(), worker._NoRedirectHandler(), *([urlrequest.ProxyHandler({})] if disable_proxies else []))

def _control_plane_request(
    control_plane_url: str, token: str, *, method: str, endpoint: str,
    payload: Mapping[str, Any] | None = None, timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None, conflict_on_409: bool = False,
    _deadline: float | None = None, _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    try:
        base_url = _validate_base_url(control_plane_url, allow_insecure_localhost=allow_insecure_localhost)
        clean_token = worker._validate_secret_token(token, worker.WORKER_TOKEN_ENV_KEY)
    except (worker.WorkerError, ValueError) as exc:
        raise WorkerDrainError(worker._redact_secret(str(exc), token)) from None
    valid_timeout = _validate_timeout(timeout_seconds, "timeout_seconds", allow_zero=False, max_value=MAX_TIMEOUT_SECONDS)
    headers = {"Accept": "application/json", "User-Agent": f"code-mower-worker/{__version__}"}
    raw_body: bytes | None = None
    if payload is not None:
        raw_body = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(raw_body))})
    req = urlrequest.Request(f"{base_url}{endpoint}", data=raw_body, method=method, headers=headers)
    req.add_unredirected_header("Authorization", f"Bearer {clean_token}")
    context = f"control-plane {method} {endpoint}"
    if opener is not None and isinstance(opener, urlrequest.OpenerDirector):
        redir = [h for h in getattr(opener, "handlers", ()) if isinstance(h, urlrequest.HTTPRedirectHandler)]
        err_3xx = [h for c in (301, 302, 303, 307, 308) for h in opener.handle_error.get("http", {}).get(c, ())]
        if not redir or any(not isinstance(h, worker._NoRedirectHandler) for h in (*redir, *err_3xx)):
            raise WorkerDrainError("refusing OpenerDirector without _NoRedirectHandler")
        if base_url.lower().startswith("http://") and any(isinstance(h, urlrequest.ProxyHandler) and getattr(h, "proxies", None) for h in getattr(opener, "handlers", ())):
            raise WorkerDrainError("refusing OpenerDirector with HTTP proxies for localhost")
    now = float(_monotonic())
    eff_deadline = now + valid_timeout if _deadline is None else min(now + valid_timeout, _deadline)
    http_opener = _build_deadline_opener(eff_deadline, _monotonic, disable_proxies=base_url.lower().startswith("http://")) if opener is None else opener
    try:
        open_rem = valid_timeout if _deadline is None else min(valid_timeout, eff_deadline - float(_monotonic()))
        if open_rem <= 0:
            raise WorkerDrainError(f"{context} timed out")
        with http_opener.open(req, timeout=open_rem) as resp:
            if float(_monotonic()) > eff_deadline:
                raise WorkerDrainError(f"{context} timed out")
            status_val = getattr(resp, "status", None)
            if status_val is None and callable(getattr(resp, "getcode", None)):
                status_val = resp.getcode()
            if status_val is not None and type(status_val) is not int:
                raise WorkerDrainError(f"{context} returned invalid HTTP status")
            if (status := 200 if status_val is None else status_val) != 200:
                raise _http_status_error(context, status, conflict_on_409=conflict_on_409)
            raw_resp = _read_response_body(resp, context=context, deadline=eff_deadline, monotonic=_monotonic)
    except WorkerDrainError:
        raise
    except worker.WorkerControlPlaneError as exc:
        raise WorkerDrainError(f"{context} unexpected redirect (HTTP {exc.status_code})", status_code=exc.status_code) from None
    except urlerror.HTTPError as exc:
        code = int(exc.code)
        with suppress(Exception):
            exc.close()
        raise _http_status_error(context, code, conflict_on_409=conflict_on_409) from None
    except (urlerror.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError, RuntimeError) as exc:
        raise WorkerDrainError(f"{context} failed: {type(exc).__name__}") from None
    return _parse_strict_json_dict(raw_resp, context=context)

def request_worker_drain(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET, reason: str = "",
    requested_by: str = "operator", if_not_draining: bool = False, timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
    _deadline: float | None = None, _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Send POST /worker/drain for global ('*') or a specific worker_id."""
    wid = _validate_worker_id(worker_id)
    if type(if_not_draining) is not bool:
        raise WorkerDrainError("if_not_draining must be a boolean")
    clean_reason = _validate_text(reason, name="reason", max_len=MAX_REASON_LEN)
    clean_by = _validate_text(requested_by, name="requested_by", max_len=MAX_REQUESTED_BY_LEN)
    payload: dict[str, Any] = {"worker_id": wid, "reason": clean_reason, "requested_by": clean_by}
    if if_not_draining:
        payload["if_not_draining"] = True
    resp = _control_plane_request(control_plane_url, token, method="POST", endpoint="/worker/drain", payload=payload, timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener, conflict_on_409=True, _deadline=_deadline, _monotonic=_monotonic)
    in_flight, drained = _non_neg_int(resp.get("in_flight_jobs")), resp.get("drained")
    try:
        if resp.get("ok") is not True or resp.get("worker_id") != wid or resp.get("draining") is not True or in_flight is None or type(drained) is not bool or drained != (in_flight == 0) or resp.get("reason") != clean_reason or resp.get("requested_by") != clean_by:
            raise WorkerDrainError("invalid")
        req_at = _validate_timeout(resp.get("requested_at"), "requested_at", allow_zero=True)
        out: dict[str, Any] = {"ok": True, "worker_id": wid, "draining": True, "reason": clean_reason, "requested_at": req_at, "requested_by": clean_by, "in_flight_jobs": in_flight, "drained": drained}
        if "drain_token" in resp:
            out["drain_token"] = _validate_drain_token(resp.get("drain_token"), name="drain_token")
        elif if_not_draining:
            raise WorkerDrainError("missing drain_token")
        if "drain_id" in resp:
            out["drain_id"] = _validate_drain_id(resp.get("drain_id"))
        elif if_not_draining:
            raise WorkerDrainError("missing drain_id")
        return out
    except WorkerDrainError:
        raise WorkerDrainError("control-plane POST /worker/drain returned invalid response payload") from None

def request_worker_resume(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET,
    expected_reason: str | None = None, expected_requested_by: str | None = None, expected_drain_token: str | None = None,
    timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS, allow_insecure_localhost: bool = False, opener: Any = None,
) -> dict[str, Any]:
    """Send POST /worker/resume for global ('*') or a specific worker_id."""
    wid = _validate_worker_id(worker_id)
    payload: dict[str, Any] = {"worker_id": wid}
    if expected_reason is not None:
        payload["expected_reason"] = _validate_text(expected_reason, name="expected_reason", max_len=MAX_REASON_LEN)
    if expected_requested_by is not None:
        payload["expected_requested_by"] = _validate_text(expected_requested_by, name="expected_requested_by", max_len=MAX_REQUESTED_BY_LEN)
    if expected_drain_token is not None:
        payload["expected_drain_token"] = _validate_drain_token(expected_drain_token, name="expected_drain_token")
    resp = _control_plane_request(control_plane_url, token, method="POST", endpoint="/worker/resume", payload=payload, timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener, conflict_on_409=True)
    in_flight = _non_neg_int(resp.get("in_flight_jobs"))
    if resp.get("ok") is not True or resp.get("worker_id") != wid or type(resp.get("draining")) is not bool or (wid == GLOBAL_DRAIN_TARGET and resp["draining"]) or in_flight is None:
        raise WorkerDrainError("control-plane POST /worker/resume returned invalid response payload")
    return {"ok": True, "worker_id": wid, "draining": resp["draining"], "in_flight_jobs": in_flight}

def _parse_status_snapshot(payload: Any) -> tuple[dict[str, tuple[str, str, float, str | None]], dict[str, tuple[int, bool, bool]], int, bool, bool, bool, int] | None:
    if not isinstance(payload, Mapping) or payload.get("schema") != WORKER_STATUS_SCHEMA:
        return None
    markers, workers, g_inf = _drain_markers(payload.get("draining_workers")), _parse_workers(payload.get("workers")), _non_neg_int(payload.get("in_flight_jobs"))
    top_dr, glob_dr, top_dn = payload.get("draining"), payload.get("global_draining"), payload.get("drained")
    if markers is None or workers is None or g_inf is None or type(top_dr) is not bool or type(glob_dr) is not bool or type(top_dn) is not bool:
        return None
    known_inf = sum(inf for inf, _, _ in workers.values())
    if known_inf > g_inf or top_dr != bool(markers) or glob_dr != (GLOBAL_DRAIN_TARGET in markers) or top_dn != (glob_dr and g_inf == 0) or any(w_dr != (glob_dr or w_id in markers) for w_id, (_, w_dr, _) in workers.items()):
        return None
    return markers, workers, g_inf, top_dr, glob_dr, top_dn, known_inf

def fetch_worker_status(
    control_plane_url: str, token: str, *, timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
    _deadline: float | None = None, _monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Fetch and validate GET /worker/status."""
    resp = _control_plane_request(control_plane_url, token, method="GET", endpoint="/worker/status", timeout_seconds=timeout_seconds, allow_insecure_localhost=allow_insecure_localhost, opener=opener, _deadline=_deadline, _monotonic=_monotonic)
    if _parse_status_snapshot(resp) is None:
        raise WorkerDrainError("control-plane GET /worker/status returned invalid response payload")
    return resp

def _drain_markers(raw: Any) -> dict[str, tuple[str, str, float, str | None]] | None:
    if not isinstance(raw, list):
        return None
    out: dict[str, tuple[str, str, float, str | None]] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        try:
            mid = _validate_worker_id(item.get("worker_id"))
            did = _validate_drain_id(item.get("drain_id"), allow_empty=True) if "drain_id" in item else None
            val = (_validate_text(item.get("reason"), name="reason", max_len=MAX_REASON_LEN), _validate_text(item.get("requested_by"), name="requested_by", max_len=MAX_REQUESTED_BY_LEN), _validate_timeout(item.get("requested_at"), "requested_at", allow_zero=True), did)
        except WorkerDrainError:
            return None
        if mid in out:
            return None
        out[mid] = val
    return out

def _marker_matches(marker: tuple[str, str, float, str | None], expected: Mapping[str, Any]) -> bool:
    exp_id = expected.get("drain_id")
    if exp_id is not None and marker[3] != exp_id:
        return False
    return marker[0] == expected["reason"] and marker[1] == expected["requested_by"] and math.isclose(marker[2], expected["requested_at"], rel_tol=0.0, abs_tol=1e-6)

def _parse_workers(raw: Any) -> dict[str, tuple[int, bool, bool]] | None:
    if not isinstance(raw, list):
        return None
    out: dict[str, tuple[int, bool, bool]] = {}
    for item in raw:
        if not isinstance(item, Mapping) or not isinstance(wid := item.get("worker_id"), str) or worker._WORKER_ID_RE.fullmatch(wid) is None or ".." in wid or wid in out:
            return None
        inf, dr, dn = _non_neg_int(item.get("in_flight_jobs")), item.get("draining"), item.get("drained")
        if inf is None or type(dr) is not bool or type(dn) is not bool or dn != (dr and inf == 0):
            return None
        out[wid] = (inf, dr, dn)
    return out

def is_target_drained(status_payload: Mapping[str, Any], *, worker_id: str = GLOBAL_DRAIN_TARGET) -> tuple[bool, int]:
    """Return (drained, in_flight_jobs) for '*' or a specific worker_id, failing closed."""
    wid = _validate_worker_id(worker_id)
    if (parsed := _parse_status_snapshot(status_payload)) is None:
        return False, 0
    markers, workers, g_inf, top_dr, glob_dr, top_dn, known_inf = parsed
    if wid == GLOBAL_DRAIN_TARGET:
        return (top_dr and glob_dr and top_dn and g_inf == 0), g_inf
    marked = wid in markers or (GLOBAL_DRAIN_TARGET in markers and glob_dr)
    if wid in workers:
        w_inf, w_dr, w_dn = workers[wid]
        return (top_dr and w_dr and w_dn and w_inf == 0 and marked), w_inf
    return (top_dr and marked and g_inf == known_inf), g_inf - known_inf

def drain_and_wait(
    control_plane_url: str, token: str, *, worker_id: str = GLOBAL_DRAIN_TARGET, reason: str = "",
    requested_by: str = "operator", if_not_draining: bool = False, wait: bool = True, timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS, request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    allow_insecure_localhost: bool = False, opener: Any = None,
    on_acquired: Callable[[Mapping[str, Any]], Any] | None = None,
    sleep: Callable[[float], Any] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Request worker drain and optionally wait until target reports 0 in-flight jobs."""
    if type(wait) is not bool:
        raise WorkerDrainError("wait must be a boolean")
    if type(if_not_draining) is not bool:
        raise WorkerDrainError("if_not_draining must be a boolean")
    wait_timeout = _validate_timeout(timeout_seconds, "timeout_seconds", allow_zero=True, max_value=MAX_TIMEOUT_SECONDS)
    poll_interval = _validate_timeout(poll_interval_seconds, "poll_interval_seconds", allow_zero=False, max_value=MAX_TIMEOUT_SECONDS)
    req_timeout = _validate_timeout(request_timeout_seconds, "request_timeout_seconds", allow_zero=False, max_value=MAX_TIMEOUT_SECONDS)
    started = float(monotonic())
    deadline = started + wait_timeout
    init_timeout = min(req_timeout, wait_timeout) if (wait and wait_timeout > 0) else req_timeout
    drain_kw: dict[str, Any] = {"_deadline": deadline, "_monotonic": monotonic} if (wait and wait_timeout > 0) else {}
    drain_resp = request_worker_drain(
        control_plane_url, token, worker_id=worker_id, reason=reason, requested_by=requested_by,
        if_not_draining=if_not_draining, timeout_seconds=init_timeout,
        allow_insecure_localhost=allow_insecure_localhost, opener=opener, **drain_kw,
    )
    if on_acquired is not None:
        on_acquired(drain_resp)
    wid = drain_resp["worker_id"]
    acquired_token = drain_resp.get("drain_token") if isinstance(drain_resp.get("drain_token"), str) else None
    remaining = int(drain_resp["in_flight_jobs"])
    def _timeout_err() -> WorkerDrainError:
        return WorkerDrainError(f"timed out after {wait_timeout:g}s waiting for worker drain ({wid}); {remaining} in-flight job(s) remaining", drain_token=acquired_token)
    base: dict[str, Any] = {**drain_resp, "waited": False, "polls": 0, "elapsed_seconds": 0.0}
    if wait and wait_timeout > 0 and float(monotonic()) > deadline:
        raise _timeout_err()
    if not wait or drain_resp["drained"]:
        return base
    polls = 0
    try:
        while True:
            if (rem := deadline - float(monotonic())) <= 0:
                raise _timeout_err()
            status = fetch_worker_status(control_plane_url, token, timeout_seconds=min(req_timeout, rem), allow_insecure_localhost=allow_insecure_localhost, opener=opener, _deadline=deadline, _monotonic=monotonic)
            polls += 1
            is_drained, remaining = is_target_drained(status, worker_id=wid)
            if (now_after := float(monotonic())) > deadline:
                raise _timeout_err()
            markers = _drain_markers(status.get("draining_workers"))
            if markers is None or wid not in markers or not _marker_matches(markers[wid], drain_resp):
                raise WorkerDrainError(f"worker drain ({wid}) was cleared or replaced before draining completed; {remaining} in-flight job(s) remaining", drain_token=acquired_token)
            if is_drained:
                return {**base, "drained": True, "in_flight_jobs": 0, "waited": True, "polls": polls, "elapsed_seconds": round(max(0.0, now_after - started), 3)}
            if (rem_sleep := deadline - float(monotonic())) <= 0:
                raise _timeout_err()
            sleep(min(poll_interval, rem_sleep))
    except WorkerDrainError as exc:
        if acquired_token is not None and exc.drain_token is None:
            exc.drain_token = acquired_token
        raise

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
        elif raw_env_token:
            parsed_env = {worker.WORKER_TOKEN_ENV_KEY: worker._validate_secret_token(raw_env_token, worker.WORKER_TOKEN_ENV_KEY)}
        else:
            raise WorkerDrainError(f"missing required {worker.WORKER_TOKEN_ENV_KEY} in {target_env} or environment")
        resolved_url = worker_service._resolve_control_plane_url(control_plane_url, existing_env=parsed_env, env=eff_env, home=base_home, allow_insecure_localhost=allow_insecure_localhost)
    except (worker.WorkerError, worker_service.WorkerServiceError, ValueError) as exc:
        raise WorkerDrainError(worker._redact_secret(str(exc), raw_env_token, parsed_env.get(worker.WORKER_TOKEN_ENV_KEY))) from None
    if resolved_url is None:
        raise WorkerDrainError("control-plane URL is required (pass control_plane_url or set CODE_MOWER_CLOUD_GATE_URL)")
    return _validate_base_url(resolved_url, allow_insecure_localhost=allow_insecure_localhost), parsed_env[worker.WORKER_TOKEN_ENV_KEY]
