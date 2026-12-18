"""Bounded transient-infrastructure retry helpers for local CLI audit runners."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import subprocess
import time
import urllib.error
from typing import Any, Callable, Mapping, TypeVar

_T = TypeVar("_T")

AUDIT_INFRA_RETRIES_ENV = "CODE_MOWER_AUDIT_INFRA_RETRIES"
DEFAULT_INFRA_RETRIES, MIN_INFRA_RETRIES, MAX_INFRA_RETRIES = 1, 0, 2
DEFAULT_INFRA_RETRY_BACKOFF_SECONDS = 5.0
TRANSIENT_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504, 529})
AUTH_HTTP_STATUS_CODES = frozenset({401, 403})
TERMINAL_VERDICTS = frozenset({"PASS", "BLOCKED", "STALE"})
_NON_RETRYABLE_EXCS = (FileNotFoundError, PermissionError, ValueError, TypeError, KeyboardInterrupt, SystemExit)
_REASON_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_BUDGET_RE = re.compile(r"budget_exhausted|max_budget_usd|exceeded\s+budget|budget\s+exceeded", re.IGNORECASE)
_STALE_HEAD_RE = re.compile(r"head[\s_-]+changed|stale[\s_-]+head|head\s+does\s+not\s+match|force-push|fetchedheadmismatch", re.IGNORECASE)
_CLI_USAGE_RE = re.compile(r"(?:^|\n)\s*usage:|(?:unrecognized|unknown|invalid)\s+(?:arguments?|options?|flags?)|missing\s+(?:required\s+)?(?:arguments?|options?|flags?)", re.IGNORECASE)
_HTTP_PREFIX = r"\b(?:http(?:/[\d.]+)?(?:\s+(?:status(?:\s+code)?|error))?|http[_\s]+status|api[_\s]+error(?:[_\s]+status)?)\s*[:=#]?\s*"
_AUTH_RE = re.compile(rf"{_HTTP_PREFIX}(?:401|403)(?![.\w])|\b401\s+unauthorized|\b403\s+forbidden|unauthorized|unauthenticated|permission[_\s]+denied|invalid[_\s]+api[_\s]+key|authentication|login\s+required|not\s+logged\s+in|token\s+expired|expired\s+token|bad\s+credentials|invalid\s+credentials|forbidden", re.IGNORECASE)
_TRANSIENT_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"{_HTTP_PREFIX}408(?![.\w])|\b408\s+request\s+timeout|request\s+timeout", re.IGNORECASE), "http_408"),
    (re.compile(rf"{_HTTP_PREFIX}500(?![.\w])", re.IGNORECASE), "http_500"),
    (re.compile(rf"{_HTTP_PREFIX}502(?![.\w])|\b502\s+bad\s+gateway|bad\s+gateway", re.IGNORECASE), "http_502"),
    (re.compile(rf"{_HTTP_PREFIX}503(?![.\w])|\b503\s+(?:service|temporarily)\s+unavailable", re.IGNORECASE), "http_503"),
    (re.compile(rf"{_HTTP_PREFIX}504(?![.\w])|\b504\s+gateway\s+time[\s-]*out|gateway\s+time[\s-]*out", re.IGNORECASE), "http_504"),
    (re.compile(rf"{_HTTP_PREFIX}529(?![.\w])|overloaded_error|\boverloaded\b", re.IGNORECASE), "overloaded"),
    (re.compile(rf"{_HTTP_PREFIX}429(?![.\w])|\b429\s+too\s+many\s+requests|rate[\s_-]*limit|too\s+many\s+requests", re.IGNORECASE), "rate_limit"),
    (re.compile(r"temporarily\s+unavailable|service\s+unavailable", re.IGNORECASE), "temporarily_unavailable"),
    (re.compile(r"econnreset|connection\s+reset", re.IGNORECASE), "connection_reset"),
    (re.compile(r"etimedout|timed\s+out|deadline[\s_]+exceeded|(?:read|connect|connection|operation|network|upstream|socket|tls\s+handshake)\s+timeout|timeout\s+(?:expired|after|reached|error|exceeded)|(?:^|\n)\s*timeout\s*(?:\n|$)", re.IGNORECASE), "timeout"),
    (re.compile(r"econnrefused|connection\s+refused", re.IGNORECASE), "connection_refused"),
    (re.compile(r"broken\s+pipe|\bepipe\b", re.IGNORECASE), "broken_pipe"),
    (re.compile(r"temporary\s+failure\s+in\s+name\s+resolution|\beai_again\b", re.IGNORECASE), "dns_error"),
)
_SIGNAL_EXIT_REASONS = {124: "exit_124_timeout", 137: "exit_137_sigkill", 143: "exit_143_sigterm"}


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def iter_json_objects(*streams: str, max_probes: int = 128) -> list[dict[str, Any]]:
    """Extract JSON dict objects from streams (scanning head and tail on long inputs)."""
    decoder, results = json.JSONDecoder(), []
    for text in streams:
        if not text:
            continue
        windows = (text[-32768:], text[:32768]) if len(text) > 65536 else (text,)
        for win in windows:
            pos, probes = 0, 0
            while probes < max_probes and (pos := win.find("{", pos)) != -1:
                probes += 1
                try:
                    obj, end = decoder.raw_decode(win, pos)
                except ValueError:
                    pos += 1
                    continue
                pos = end
                if isinstance(obj, dict):
                    results.append(obj)
            if pos != -1 and probes >= max_probes:
                rpos, rprobes = len(win), 0
                while rprobes < max_probes and (rpos := win.rfind("{", pos, rpos)) != -1:
                    rprobes += 1
                    try:
                        obj, _ = decoder.raw_decode(win, rpos)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        results.append(obj)
    return results


def _sanitize_reason_code(raw: Any, *, fallback: str = "transient_infra_failure") -> str:
    if isinstance(raw, str) and _REASON_SLUG_RE.fullmatch(cleaned := raw.strip().lower()):
        return cleaned
    return fallback


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _coerce_http_status(value: Any) -> int | None:
    if _is_plain_int(value):
        return value if 100 <= value <= 599 else None
    if isinstance(value, str) and (s := value.strip()).isascii() and s.isdigit():
        n = int(s)
        return n if 100 <= n <= 599 else None
    return None


def _classify_http_status(code: int) -> tuple[bool, str]:
    if code in AUTH_HTTP_STATUS_CODES:
        return False, "auth_error"
    if code in TRANSIENT_HTTP_STATUS_CODES:
        return True, f"http_{code}"
    return False, ("http_client_error" if 400 <= code < 500 else "http_error")


def resolve_infra_retry_limit(env: Mapping[str, str] | None = None, default: int = DEFAULT_INFRA_RETRIES) -> int:
    """Resolve bounded transient infra retry limit (`0..2`) from env."""
    if not _is_plain_int(default) or not (MIN_INFRA_RETRIES <= default <= MAX_INFRA_RETRIES):
        raise ValueError(f"default infra retry limit must be in {MIN_INFRA_RETRIES}..{MAX_INFRA_RETRIES}, got {default!r}")
    raw = (os.environ if env is None else env).get(AUDIT_INFRA_RETRIES_ENV)
    if raw is None or not (stripped := str(raw).strip()):
        return default
    if not stripped.isascii() or not stripped.isdigit():
        raise ValueError(f"Invalid {AUDIT_INFRA_RETRIES_ENV} value {raw!r}; expected integer {MIN_INFRA_RETRIES}..{MAX_INFRA_RETRIES}")
    return min(int(stripped), MAX_INFRA_RETRIES)


def _non_retryable_text_reason(text: str) -> str | None:
    if not text:
        return None
    return next((r for p, r in ((_BUDGET_RE, "budget_exhausted"), (_STALE_HEAD_RE, "stale_head"), (_AUTH_RE, "auth_error"), (_CLI_USAGE_RE, "cli_usage_error")) if p.search(text)), None)


def _classify_exit_and_text(*, returncode: int | None, stderr_text: str, summary_text: str, http_status: int | None = None) -> tuple[bool, str]:
    combined = "\n".join(p for p in (summary_text, stderr_text) if p)
    if (blocked := _non_retryable_text_reason(combined)) is not None:
        return False, blocked
    if http_status is not None:
        return _classify_http_status(http_status)
    if returncode in (None, 0) and not stderr_text.strip() and summary_text.strip().upper() in TERMINAL_VERDICTS:
        return False, "terminal_verdict"
    if _is_plain_int(returncode):
        if returncode < 0:
            return True, f"signal_{-returncode}"
        if returncode in _SIGNAL_EXIT_REASONS:
            return True, _SIGNAL_EXIT_REASONS[returncode]
    for pattern, reason in _TRANSIENT_TEXT_PATTERNS:
        if pattern.search(combined):
            return True, reason
    return False, ("non_transient_exit" if _is_plain_int(returncode) and returncode != 0 else "not_transient")


def is_transient_infra_failure(*, exc: BaseException | None = None, returncode: int | None = None, stderr: Any = "", summary: Any = "", http_status: int | str | None = None) -> tuple[bool, str]:
    """Return ``(retryable, sanitized_reason)`` for a CLI/transport failure."""
    stderr_text, summary_text, parsed_status = _coerce_text(stderr), _coerce_text(summary), _coerce_http_status(http_status)
    if exc is None:
        return _classify_exit_and_text(returncode=returncode, stderr_text=stderr_text, summary_text=summary_text, http_status=parsed_status)
    if isinstance(exc, _NON_RETRYABLE_EXCS):
        return False, "non_retryable_exception"
    if isinstance(exc, subprocess.TimeoutExpired):
        timeout_diag = "\n".join(p for p in (summary_text, stderr_text, _coerce_text(exc.stderr)) if p)
        if (blocked := _non_retryable_text_reason(timeout_diag)) is not None:
            return False, blocked
        if parsed_status is not None and not (st := _classify_http_status(parsed_status))[0]:
            return st
        return True, "subprocess_timeout"
    if isinstance(exc, urllib.error.HTTPError):
        code = _coerce_http_status(getattr(exc, "code", None))
        return _classify_http_status(code) if code is not None else (False, "http_error")
    for exc_type, reason in ((TimeoutError, "timeout_error"), (ConnectionError, "connection_error"), (socket.gaierror, "dns_error")):
        if isinstance(exc, exc_type):
            return True, reason
    if isinstance(exc, urllib.error.URLError):
        reason_obj = getattr(exc, "reason", None)
        if isinstance(reason_obj, (FileNotFoundError, PermissionError, ValueError)):
            return False, "non_retryable_exception"
        if (blocked := _non_retryable_text_reason(f"{summary_text}\n{stderr_text}\n{exc}\n{_coerce_text(reason_obj)}")) is not None:
            return False, blocked
        return True, "url_error"
    if isinstance(exc, subprocess.CalledProcessError):
        return _classify_exit_and_text(returncode=exc.returncode if returncode is None else returncode, stderr_text="\n".join(p for p in (stderr_text, _coerce_text(exc.stderr)) if p), summary_text=summary_text)
    return False, "non_retryable_exception"


def _unpack_decision(decision: bool | tuple[bool, str]) -> tuple[bool, str]:
    if isinstance(decision, tuple) and len(decision) == 2:
        return bool(decision[0]), _sanitize_reason_code(decision[1])
    return bool(decision), "transient_infra_failure"


def run_with_infra_retry(
    fn: Callable[[], _T],
    *,
    max_retries: int | None = None,
    backoff_seconds: float = DEFAULT_INFRA_RETRY_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], Any] | None = None,
    is_retryable_result: Callable[[_T], bool | tuple[bool, str]] | None = None,
    is_retryable_exception: Callable[[BaseException], bool | tuple[bool, str]] | None = None,
    on_retry: Callable[[int, str], None] | None = None,
) -> tuple[_T, dict[str, Any]]:
    """Run ``fn()`` with at most ``max_retries`` retries on transient infra failures."""
    if max_retries is None:
        retry_limit = resolve_infra_retry_limit()
    elif not _is_plain_int(max_retries) or max_retries < MIN_INFRA_RETRIES:
        raise ValueError(f"max_retries must be a non-negative integer, got {max_retries!r}")
    else:
        retry_limit = min(max_retries, MAX_INFRA_RETRIES)
    if isinstance(backoff_seconds, bool) or not isinstance(backoff_seconds, (int, float)) or not math.isfinite(backoff_seconds) or backoff_seconds < 0:
        raise ValueError(f"backoff_seconds must be a finite number >= 0, got {backoff_seconds!r}")
    effective_sleep = time.sleep if sleep_fn is None else sleep_fn
    attempts, infra_retry_attempted, infra_retry_reason = 0, False, None
    while True:
        attempts += 1
        try:
            result = fn()
        except Exception as exc:
            retryable, reason = _unpack_decision(is_retryable_exception(exc)) if is_retryable_exception is not None else is_transient_infra_failure(exc=exc)
            if not retryable or attempts > retry_limit:
                raise
        else:
            retryable, reason = _unpack_decision(is_retryable_result(result)) if is_retryable_result is not None else (False, "transient_infra_failure")
            if not retryable or attempts > retry_limit:
                return result, {"attempts": attempts, "infra_retry_attempted": infra_retry_attempted, "infra_retry_reason": infra_retry_reason}
        infra_retry_attempted, infra_retry_reason = True, _sanitize_reason_code(reason)
        if on_retry is not None:
            on_retry(attempts, infra_retry_reason)
        if backoff_seconds > 0:
            effective_sleep(backoff_seconds)
