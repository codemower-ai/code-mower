"""Wait-for-gate helpers for `code-mower decide --post --wait`."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from . import decisions

GATE_STATUS_CONTEXT = "code-mower/gate"
DEFAULT_WAIT_TIMEOUT_SECONDS, DEFAULT_WAIT_INTERVAL_SECONDS, MAX_STATUS_PAGES = 180.0, 5.0, 10
_TRUSTED_GATE_BOTS = frozenset({"code-mower-gate[bot]", "code-mower-cloud-gate[bot]", "code-mower-app[bot]"})
_APP_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?(?:\[bot\])?$")


def _trusted_gate_bots() -> frozenset[str]:
    raw = decisions._compact(os.environ.get("CODE_MOWER_GITHUB_APP_SLUG", "")).lower()
    if raw and not _APP_SLUG_RE.fullmatch(raw):
        raise RuntimeError(f"invalid CODE_MOWER_GITHUB_APP_SLUG: {raw!r}")
    return _TRUSTED_GATE_BOTS | ({raw if raw.endswith("[bot]") else f"{raw}[bot]"} if raw else set())


def _parse_iso_utc(raw: Any, *, field: str) -> datetime:
    if not isinstance(raw, str) or not (text := raw.strip()):
        raise RuntimeError(f"GitHub API payload omitted valid {field} timestamp")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError(f"GitHub API payload had malformed {field} timestamp: {text!r}") from exc
    if dt.tzinfo is None:
        raise RuntimeError(f"GitHub API payload {field} timestamp must include timezone")
    return dt.astimezone(timezone.utc)


def _format_http_error(exc: urllib.error.HTTPError) -> str:
    msg = ""
    try:
        parsed = json.loads(exc.read(2048).decode("utf-8", errors="replace"))
        msg = decisions._compact(parsed["message"], 200) if isinstance(parsed, Mapping) and isinstance(parsed.get("message"), str) else ""
    except Exception:
        pass
    finally:
        if getattr(exc, "fp", None) is not None:
            exc.close()
    detail = msg or decisions._compact(getattr(exc, "reason", ""), 200)
    return f"HTTP {exc.code}: {detail}" if detail else f"HTTP {exc.code}"


def _bounded_timeout(timeout: float, deadline: float | None, monotonic_fn: Callable[[], float]) -> float:
    rem = float(timeout) if deadline is None else (deadline - monotonic_fn())
    if deadline is not None and rem <= 0:
        raise RuntimeError("timed out before completing GitHub API request")
    return max(0.1, min(30.0, rem))


def _gh_single_request(method: str, path: str, *, token: str, body: Mapping[str, Any] | None, timeout: float) -> Any:
    if token:
        try:
            return decisions._github_request(method, path, token=token, body=body, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(_format_http_error(exc)) from None
    cmd = ["gh", "api", "--hostname", "github.com", *(["--method", method] if method != "GET" else []), path.lstrip("/"), *(["--input", "-"] if body is not None else [])]
    proc = subprocess.run(cmd, input=json.dumps(body) if body is not None else None, check=False, text=True, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api exited {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc


def _gh_api_json(method: str, path: str, *, token: str = "", body: Mapping[str, Any] | None = None, paginate: bool = False, timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> Any:
    if not paginate:
        return _gh_single_request(method, path, token=token, body=body, timeout=_bounded_timeout(timeout, deadline, monotonic_fn))
    items, sep = [], "&" if "?" in path else "?"
    for page in range(1, MAX_STATUS_PAGES + 1):
        data = _gh_single_request(method, f"{path}{sep}page={page}", token=token, body=body, timeout=_bounded_timeout(timeout, deadline, monotonic_fn))
        if not isinstance(data, list):
            raise RuntimeError("GitHub API returned non-list status page")
        items.extend(data)
        if len(data) < 100:
            break
    return items


def require_open_pr_at_sha(repo: str, pr_number: int, head_sha: str, *, expected_base_ref: str = "", token: str = "", timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> str:
    payload = _gh_api_json("GET", f"/repos/{repo}/pulls/{pr_number}", token=token, timeout=timeout, deadline=deadline, monotonic_fn=monotonic_fn)
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"unexpected PR payload for {repo}#{pr_number}")
    head, base = payload.get("head"), payload.get("base")
    live_sha = decisions._validate_head_sha(str(head.get("sha") if isinstance(head, Mapping) else ""))
    base_ref = decisions._compact(base.get("ref") if isinstance(base, Mapping) else "", 200)
    state = "merged" if payload.get("merged") is True else decisions._compact(payload.get("state")).lower()
    if not base_ref:
        raise RuntimeError(f"PR #{pr_number} payload omitted base.ref")
    if state != "open":
        raise RuntimeError(f"PR #{pr_number} is not open (state: {state or 'unknown'})")
    if live_sha != head_sha:
        raise RuntimeError(f"PR #{pr_number} head SHA moved from {head_sha} to {live_sha}")
    if expected_base_ref and base_ref != expected_base_ref:
        raise RuntimeError(f"PR #{pr_number} base branch changed from {expected_base_ref!r} to {base_ref!r}")
    return base_ref


def fetch_gate_status(repo: str, head_sha: str, *, token: str = "", timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> tuple[str, str, datetime | None, int | None]:
    trusted_bots = _trusted_gate_bots()
    entries = _gh_api_json("GET", f"/repos/{repo}/commits/{head_sha}/statuses?per_page=100", token=token, paginate=True, timeout=timeout, deadline=deadline, monotonic_fn=monotonic_fn)
    if not isinstance(entries, list):
        raise RuntimeError(f"unexpected commit statuses payload for {head_sha}")
    expected_url = f"https://api.github.com/repos/{repo.lower()}/statuses/{head_sha}"
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise RuntimeError(f"unexpected commit status entry for {head_sha}")
        if decisions._compact(entry.get("context")).lower() != GATE_STATUS_CONTEXT:
            continue
        if decisions._compact(entry.get("url"), 500).lower() != expected_url:
            raise RuntimeError(f"commit status payload SHA mismatch for {head_sha}")
        creator = entry.get("creator")
        login = decisions._compact(creator.get("login") if isinstance(creator, Mapping) else "").lower()
        if login not in trusted_bots:
            raise RuntimeError(f"untrusted {GATE_STATUS_CONTEXT} status publisher: {login or 'unknown'}")
        status_id = entry.get("id")
        if isinstance(status_id, bool) or not isinstance(status_id, int) or status_id <= 0:
            raise RuntimeError(f"commit status payload omitted positive integer id for {head_sha}")
        updated_at = _parse_iso_utc(entry.get("updated_at") or entry.get("created_at"), field="status updated_at")
        return decisions._compact(entry.get("state")).lower() or "missing", decisions._compact(entry.get("description"), 200), updated_at, status_id
    if len(entries) >= MAX_STATUS_PAGES * 100:
        raise RuntimeError(f"commit statuses pagination limit exceeded for {head_sha}")
    return "missing", "", None, None


def wait_for_gate(repo: str, pr_number: int, head_sha: str, *, expected_base_ref: str = "", min_updated_at: datetime | None = None, pre_post_status_id: int | None = None, token: str = "", timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS, interval: float = DEFAULT_WAIT_INTERVAL_SECONDS, sleep_fn: Callable[[float], None] | None = None, monotonic_fn: Callable[[], float] | None = None) -> str:
    sleep_cb, monotonic_cb = sleep_fn or time.sleep, monotonic_fn or time.monotonic
    deadline, last_err = monotonic_cb() + timeout, f"timed out waiting for {GATE_STATUS_CONTEXT} on {head_sha}"
    while True:
        if deadline - monotonic_cb() <= 0:
            raise RuntimeError(last_err)
        require_open_pr_at_sha(repo, pr_number, head_sha, expected_base_ref=expected_base_ref, token=token, deadline=deadline, monotonic_fn=monotonic_cb)
        state, desc, status_at, status_id = fetch_gate_status(repo, head_sha, token=token, deadline=deadline, monotonic_fn=monotonic_cb)
        remaining = deadline - monotonic_cb()
        fresh = (min_updated_at is None or (status_at is not None and status_at > min_updated_at)) and (pre_post_status_id is None or (status_id is not None and status_id > pre_post_status_id))
        if remaining >= 0 and state == "success" and fresh:
            require_open_pr_at_sha(repo, pr_number, head_sha, expected_base_ref=expected_base_ref, token=token, deadline=deadline, monotonic_fn=monotonic_cb)
            if deadline - monotonic_cb() < 0:
                raise RuntimeError(f"timed out waiting for {GATE_STATUS_CONTEXT} on {head_sha}")
            return "success"
        stale = ", stale pre-decision status" if (state == "success" and not fresh) else ""
        last_err = f"timed out waiting for {GATE_STATUS_CONTEXT} on {head_sha} (last state: {state}{stale}{f': {desc}' if desc else ''})"
        if remaining <= 0:
            raise RuntimeError(last_err)
        sleep_cb(min(interval, remaining))


def run_post_wait(repo: str, pr_number: int, head_sha: str, body: str, *, token: str, timeout: float, interval: float) -> tuple[str, str, str]:
    target_sha = head_sha or decisions._fetch_pr_head_sha(repo, pr_number, token=token)
    _, _, pre_status_at, pre_status_id = fetch_gate_status(repo, target_sha, token=token)
    base_ref = require_open_pr_at_sha(repo, pr_number, target_sha, token=token)
    stage = "post decision comment"
    try:
        posted = _gh_api_json("POST", f"/repos/{repo}/issues/{pr_number}/comments", token=token, body={"body": body})
        url = decisions._validate_comment_url(posted)
        posted_at = _parse_iso_utc(posted.get("created_at") if isinstance(posted, Mapping) else None, field="comment created_at")
        min_at = max(posted_at, pre_status_at) if pre_status_at is not None else posted_at
        stage = f"wait for {GATE_STATUS_CONTEXT} after posting {url}"
        gate_status = wait_for_gate(repo, pr_number, target_sha, expected_base_ref=base_ref, min_updated_at=min_at, pre_post_status_id=pre_status_id, token=token, timeout=timeout, interval=interval)
    except Exception as exc:
        raise RuntimeError(f"failed to {stage}: {exc}") from exc
    return url, target_sha, gate_status
