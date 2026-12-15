"""Redacted GitHub API helpers for doctor checks."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Mapping

from .privacy import auth_probe_output_detail

_SAFE_HTTP_STATUS_CODES = frozenset({401, 403, 404, 422, 429, 500, 502, 503, 504})
_HTTP_STATUS_PATTERN = re.compile(r"\bHTTP\s+(\d{3})\b")


def _sanitized_http_status(*texts: str) -> int | None:
    """Extract only an allowlisted numeric HTTP status code from gh api output."""

    for text in texts:
        if not text:
            continue
        match = _HTTP_STATUS_PATTERN.search(text)
        if match:
            code = int(match.group(1))
            if code in _SAFE_HTTP_STATUS_CODES:
                return code
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, Mapping):
                raw_status = parsed.get("status")
                if isinstance(raw_status, (int, str)) and str(raw_status).isdigit():
                    code = int(str(raw_status))
                    if code in _SAFE_HTTP_STATUS_CODES:
                        return code
    return None


def _sanitized_http_403_reason(*texts: str) -> str | None:
    """Classify an HTTP 403 response into a safe, allowlisted reason without leaking raw text."""

    combined = " ".join(text for text in texts if text).casefold()
    if not combined:
        return None
    if "rate limit" in combined:
        return "rate_limit"
    if "saml" in combined or "sso" in combined:
        return "saml_sso"
    if any(
        marker in combined
        for marker in (
            "resource not accessible by personal access token",
            "resource not accessible by integration",
            "must have",
            "permissions",
        )
    ):
        return "token_scope"
    return None


def _github_api_payload(
    gh_path: str,
    endpoint: str,
    *,
    http_timeout: int,
    method: str | None = None,
    json_body: Mapping[str, Any] | None = None,
) -> tuple[Any | None, dict[str, Any]]:
    cmd = [gh_path, "api", *(["-X", method] if method else ()), endpoint, *(["--input", "-"] if json_body is not None else ())]
    try:
        completed = subprocess.run(
            cmd,
            input=json.dumps(json_body) if json_body is not None else None,
            capture_output=True,
            text=True,
            check=False,
            timeout=http_timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, {"error_type": exc.__class__.__name__}
    output = (completed.stdout or completed.stderr or "").strip()
    detail: dict[str, Any] = {
        "endpoint": endpoint,
        **({"method": method} if method else {}),
        "returncode": completed.returncode,
        **auth_probe_output_detail(output),
    }
    if completed.returncode != 0:
        http_status = _sanitized_http_status(completed.stderr or "", completed.stdout or "")
        if http_status is not None:
            detail["http_status"] = http_status
            if http_status == 403:
                reason = _sanitized_http_403_reason(completed.stderr or "", completed.stdout or "")
                if reason is not None:
                    detail["http_403_reason"] = reason
        return None, detail
    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        detail["parse_error"] = "json"
        return None, detail
    return payload, detail


def _github_api_json(
    gh_path: str,
    endpoint: str,
    *,
    http_timeout: int,
    method: str | None = None,
    json_body: Mapping[str, Any] | None = None,
) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
    payload, detail = _github_api_payload(
        gh_path,
        endpoint,
        http_timeout=http_timeout,
        method=method,
        json_body=json_body,
    )
    if payload is None:
        return None, detail
    if not isinstance(payload, Mapping):
        detail["parse_error"] = "not_object"
        return None, detail
    return payload, detail


def _github_api_patch_json(
    gh_path: str,
    endpoint: str,
    *,
    payload: Mapping[str, Any],
    http_timeout: int,
) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
    return _github_api_json(gh_path, endpoint, http_timeout=http_timeout, method="PATCH", json_body=payload)


def _github_api_put_json(gh_path: str, endpoint: str, *, payload: Mapping[str, Any], http_timeout: int) -> tuple[Mapping[str, Any] | None, dict[str, Any]]:
    return _github_api_json(gh_path, endpoint, http_timeout=http_timeout, method="PUT", json_body=payload)


def _github_api_list(
    gh_path: str,
    endpoint: str,
    *,
    http_timeout: int,
) -> tuple[list[Any] | None, dict[str, Any]]:
    payload, detail = _github_api_payload(
        gh_path,
        endpoint,
        http_timeout=http_timeout,
    )
    if payload is None:
        return None, detail
    if not isinstance(payload, list):
        detail["parse_error"] = "not_list"
        return None, detail
    return payload, detail
