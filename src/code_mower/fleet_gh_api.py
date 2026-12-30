"""GitHub API retry and transport helpers for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, timezone
import email
from email import utils as email_utils
import json
import math
import random
import re
import shutil
import subprocess
import time
from typing import Any

from . import fleet_exec
from .doctor_checks.github_api import _SAFE_HTTP_STATUS_CODES, _sanitized_http_status
from .fleet_thin_upgrade import DEFAULT_TIMEOUT
from .fleet_web_metadata import _json_or_none

DEFAULT_GH_API_MAX_ATTEMPTS, DEFAULT_GH_API_INITIAL_DELAY, DEFAULT_GH_API_MAX_DELAY, DEFAULT_GH_API_MAX_RETRY_AFTER = 4, 0.5, 4.0, 10.0
_GH_SECONDARY_RATE_LIMIT_MIN_WAIT = 60.0
_GH_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_GH_403_RATE_LIMIT_RE = re.compile(
    r"\b(?:secondary\s+rate\s+limit|api\s+rate\s+limit|rate\s+limit(?:\s+exceeded)?|abuse\s+detection)\b",
    re.IGNORECASE,
)
_GH_TRANSIENT_NETWORK_RE = re.compile(
    r"(?:connection reset by peer|broken pipe|unexpected eof|:\s*eof\b|i/o timeout|tls handshake timeout|"
    r"context deadline exceeded|connection timed out|client connection lost|server closed idle connection|"
    r"temporary failure in name resolution)",
    re.IGNORECASE,
)
_RETRY_AFTER_RE = re.compile(r"(?im)\bretry-after\s*:\s*([^\r\n]*)")
_RETRY_AFTER_NUM_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?\Z")
_GH_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})\b[^\n]*\n")


def _split_gh_include_output(stdout: str) -> tuple[int | None, Mapping[str, str], str]:
    if not stdout.startswith("HTTP/"):
        return None, {}, stdout
    body, status_code, headers = stdout.replace("\r\n", "\n"), None, {}
    for _ in range(5):
        if not (match := _GH_HTTP_STATUS_LINE_RE.match(body)):
            break
        code = int(match.group(1))
        status_code = code if 100 <= code <= 599 else None
        header_block, body = body.split("\n\n", 1) if "\n\n" in body else (body, "")
        headers = email.message_from_string(header_block.split("\n", 1)[1] if "\n" in header_block else "")
    return status_code, headers, body


def _parse_retry_after_value(raw: str, *, now_fn: Callable[[], datetime] | None = None) -> float | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _RETRY_AFTER_NUM_RE.fullmatch(cleaned):
        val = float(cleaned)
        return val if (math.isfinite(val) and val >= 0) else None
    with suppress(TypeError, ValueError, OverflowError):
        dt = email_utils.parsedate_to_datetime(cleaned)
        if dt.tzinfo is not None:
            now_utc = (now_fn() if now_fn is not None else datetime.now(timezone.utc)).astimezone(timezone.utc)
            delta = (dt.astimezone(timezone.utc) - now_utc).total_seconds()
            if math.isfinite(delta) and delta > 0:
                return delta
    return None


def _header_get_ci(headers: Mapping[str, str] | None, name: str) -> str | None:
    if headers is None:
        return None
    if isinstance(val := headers.get(name), str):
        return val
    target = name.lower()
    return next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == target and isinstance(v, str)), None)


def _extract_gh_cooldown(
    status: int | None, stderr: str, headers: Mapping[str, str] | None, *, now_fn: Callable[[], datetime] | None = None,
) -> tuple[bool, float | None]:
    if (hdr_ra := _header_get_ci(headers, "Retry-After")) is not None:
        return True, _parse_retry_after_value(hdr_ra, now_fn=now_fn)
    if stderr and (match := _RETRY_AFTER_RE.search(stderr)):
        return True, _parse_retry_after_value(match.group(1), now_fn=now_fn)
    if (_header_get_ci(headers, "X-RateLimit-Remaining") or "").strip() == "0":
        reset = (_header_get_ci(headers, "X-RateLimit-Reset") or "").strip()
        if reset.isascii() and reset.isdigit() and len(reset) <= 18:
            now_ts = (now_fn() if now_fn is not None else datetime.now(timezone.utc)).astimezone(timezone.utc).timestamp()
            delta = float(int(reset)) - now_ts
            return True, (max(0.0, delta) if math.isfinite(delta) else None)
        return True, None
    if status in (403, 429):
        return True, _GH_SECONDARY_RATE_LIMIT_MIN_WAIT
    return False, None


def _is_retryable_gh_api_failure(status: int | None, stderr: str, body: str, headers: Mapping[str, str] | None = None) -> bool:
    if status in _GH_RETRYABLE_HTTP_STATUSES:
        return True
    if status == 403:
        if _header_get_ci(headers, "Retry-After") is not None or (_header_get_ci(headers, "X-RateLimit-Remaining") or "").strip() == "0":
            return True
        return bool(_GH_403_RATE_LIMIT_RE.search(f"{stderr}\n{body}"))
    return (status is None or 200 <= status < 300) and bool(_GH_TRANSIENT_NETWORK_RE.search(stderr))


def _gh_api_retry_delay(
    attempt: int, *, status: int | None = None, stderr: str, headers: Mapping[str, str], initial_delay: float, max_delay: float, max_retry_after: float, random_fn: Callable[[], float], now_fn: Callable[[], datetime] | None = None,
) -> float | None:
    has_cooldown, wait = _extract_gh_cooldown(status, stderr, headers, now_fn=now_fn)
    if has_cooldown:
        return wait if (wait is not None and wait <= float(max_retry_after)) else None
    base_delay = min(float(max_delay), float(initial_delay) * (2 ** (attempt - 1)))
    return min(float(max_delay), base_delay + (base_delay * 0.25 * max(0.0, min(1.0, float(random_fn())))))


def _default_gh_api(
    endpoint: str, *, method: str = "GET", timeout: float = DEFAULT_TIMEOUT, hostname: str = "github.com",
    env: Mapping[str, str] | None = None, body: Mapping[str, Any] | None = None,
    max_attempts: int = DEFAULT_GH_API_MAX_ATTEMPTS, initial_delay: float = DEFAULT_GH_API_INITIAL_DELAY,
    max_delay: float = DEFAULT_GH_API_MAX_DELAY, max_retry_after: float = DEFAULT_GH_API_MAX_RETRY_AFTER,
    sleep: Callable[[float], None] | None = None, random_fn: Callable[[], float] | None = None,
) -> tuple[Any | None, int | None, str | None]:
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1, got {max_attempts!r}")
    if any(isinstance(v, bool) or not math.isfinite(float(v)) or float(v) < 0 for v in (initial_delay, max_delay, max_retry_after)):
        raise ValueError("gh api retry backoff parameters must be finite and non-negative")
    sleep_fn, rand_fn = (time.sleep if sleep is None else sleep), (random.random if random_fn is None else random_fn)
    if not (gh_path := shutil.which("gh")): return None, None, "gh CLI not found on PATH"  # noqa: E701
    try:
        host = fleet_exec.validate_host(hostname)
    except fleet_exec.RunnerError as exc:
        return None, None, str(exc)
    norm_method = method.strip().upper()
    can_retry = norm_method == "GET" and body is None
    total_attempts = max_attempts if can_retry else 1
    argv = [gh_path, "api", "--hostname", host, *(["--include"] if can_retry else ()), *(["-X", method] if method != "GET" else ()), endpoint, *(["--input", "-"] if body is not None else ())]
    payload_input, run_env = (json.dumps(body) if body is not None else None), (dict(env) if env is not None else None)
    for attempt in range(1, total_attempts + 1):
        try:
            proc = subprocess.run(argv, shell=False, capture_output=True, text=True, check=False, timeout=timeout, input=payload_input, env=run_env)
        except subprocess.TimeoutExpired as exc:
            out_txt = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout if isinstance(exc.stdout, str) else "")
            err_txt = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr if isinstance(exc.stderr, str) else "")
            hdr_st, resp_hdrs, resp_body = _split_gh_include_output(out_txt) if can_retry else (None, {}, out_txt)
            st = (hdr_st if hdr_st >= 400 else None) if hdr_st is not None else _sanitized_http_status(err_txt, resp_body)
            if (
                attempt < total_attempts
                and (st is None or _is_retryable_gh_api_failure(st, err_txt, resp_body, resp_hdrs))
                and (delay := _gh_api_retry_delay(attempt, status=st, stderr=err_txt, headers=resp_hdrs, initial_delay=initial_delay, max_delay=max_delay, max_retry_after=max_retry_after, random_fn=rand_fn)) is not None
            ):
                if delay > 0:
                    sleep_fn(delay)
                continue
            return None, None, exc.__class__.__name__
        except OSError as exc:
            return None, None, exc.__class__.__name__
        stdout_raw = proc.stdout if isinstance(proc.stdout, str) else ""
        hdr_status, resp_headers, resp_body = _split_gh_include_output(stdout_raw) if can_retry else (None, {}, stdout_raw)
        if proc.returncode == 0:
            if not resp_body.strip():
                return {}, (hdr_status if (hdr_status is not None and 200 <= hdr_status < 300) else (204 if norm_method == "DELETE" else 200)), None
            return (parsed, 200, None) if (parsed := _json_or_none(resp_body)) is not None else (None, 200, "invalid JSON response")
        stderr_txt = proc.stderr if isinstance(proc.stderr, str) else ""
        raw_st = hdr_status if hdr_status is not None else _sanitized_http_status(stderr_txt, resp_body)
        st = raw_st if raw_st in _SAFE_HTTP_STATUS_CODES else None
        if attempt < total_attempts and _is_retryable_gh_api_failure(raw_st, stderr_txt, resp_body, resp_headers):
            delay = _gh_api_retry_delay(attempt, status=raw_st, stderr=stderr_txt, headers=resp_headers, initial_delay=initial_delay, max_delay=max_delay, max_retry_after=max_retry_after, random_fn=rand_fn)
            if delay is not None:
                if delay > 0:
                    sleep_fn(delay)
                continue
        return None, st, (f"HTTP {st}" if st is not None else f"gh api failed (exit {proc.returncode})")
    return None, None, "gh api failed"
