"""Wait-for-gate and exact-SHA squash-merge helpers for `code-mower decide`."""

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
_BUILDER_LABEL_RE = re.compile(r"^builder:([a-z0-9][a-z0-9._-]{0,31})$")
_HOLD_LABEL_RE = re.compile(r"^(?:needs-.+-(?:audit|review)|owner-decision|needs-owner|do-not-merge|hold)$")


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


def _gh_api_json(method: str, path: str, *, token: str = "", body: Mapping[str, Any] | None = None, paginate: bool = False, timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> Any:
    if token:
        try:
            if not paginate:
                return decisions._github_request(method, path, token=token, body=body, timeout=_bounded_timeout(timeout, deadline, monotonic_fn))
            items, sep = [], "&" if "?" in path else "?"
            for page in range(1, MAX_STATUS_PAGES + 1):
                data = decisions._github_request(method, f"{path}{sep}page={page}", token=token, body=body, timeout=_bounded_timeout(timeout, deadline, monotonic_fn))
                if not isinstance(data, list):
                    raise RuntimeError("GitHub API returned non-list status page")
                items.extend(data)
                if len(data) < 100:
                    break
            return items
        except urllib.error.HTTPError as exc:
            raise RuntimeError(_format_http_error(exc)) from None
    cmd = ["gh", "api", "--hostname", "github.com", *(["--paginate", "--slurp"] if paginate else []), *(["--method", method] if method != "GET" else []), path.lstrip("/"), *(["--input", "-"] if body is not None else [])]
    proc = subprocess.run(cmd, input=json.dumps(body) if body is not None else None, check=False, text=True, capture_output=True, timeout=_bounded_timeout(timeout, deadline, monotonic_fn))
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api exited {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc


def _extract_pr_labels(raw_labels: Any, *, require_single: bool) -> tuple[str, frozenset[str]]:
    if not isinstance(raw_labels, list):
        if require_single:
            raise RuntimeError("PR payload omitted labels list")
        return "", frozenset()
    tokens, holds = [], set()
    for item in raw_labels:
        if not isinstance(item, Mapping) or not isinstance(raw_name := item.get("name"), str):
            if require_single:
                raise RuntimeError("PR payload contained malformed label entry")
            continue
        lower = (stripped := raw_name.strip()).lower()
        if _HOLD_LABEL_RE.fullmatch(lower):
            holds.add(lower)
        if not lower.startswith("builder:"):
            continue
        if not (match := _BUILDER_LABEL_RE.fullmatch(lower)) or raw_name != stripped:
            if require_single:
                raise RuntimeError(f"malformed builder label on PR: {raw_name!r}")
            continue
        if match.group(1) not in tokens:
            tokens.append(match.group(1))
    if require_single and len(tokens) != 1:
        raise RuntimeError(f"PR requires exactly one builder:<vendor> label for --merge (found: {', '.join(tokens) or 'none'})")
    return (tokens[0] if len(tokens) == 1 else ""), frozenset(holds)


def require_open_pr_at_sha(repo: str, pr_number: int, head_sha: str, *, expected_base: tuple[str, str] | None = None, expected_builder_token: str | None = None, require_single_builder: bool = False, token: str = "", timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> tuple[bool | None, str, bool, tuple[str, str], str, str, frozenset[str], datetime]:
    payload = _gh_api_json("GET", f"/repos/{repo}/pulls/{pr_number}", token=token, timeout=timeout, deadline=deadline, monotonic_fn=monotonic_fn)
    if not isinstance(payload, Mapping):
        raise RuntimeError(f"unexpected PR payload for {repo}#{pr_number}")
    head, base = payload.get("head"), payload.get("base")
    live_sha = decisions._validate_head_sha(str(head.get("sha") if isinstance(head, Mapping) else ""))
    base_ref = decisions._compact(base.get("ref") if isinstance(base, Mapping) else "", 200)
    base_sha = decisions._validate_head_sha(str(base.get("sha") if isinstance(base, Mapping) else "")) if (isinstance(base, Mapping) and base.get("sha") is not None) else ""
    state = "merged" if payload.get("merged") is True else decisions._compact(payload.get("state")).lower()
    if not base_ref:
        raise RuntimeError(f"PR #{pr_number} payload omitted base.ref")
    if state != "open":
        raise RuntimeError(f"PR #{pr_number} is not open (state: {state or 'unknown'})")
    if live_sha != head_sha:
        raise RuntimeError(f"PR #{pr_number} head SHA moved from {head_sha} to {live_sha}")
    if expected_base and (base_ref != expected_base[0] or (expected_base[1] and base_sha != expected_base[1])):
        raise RuntimeError(f"PR #{pr_number} base branch/SHA changed from {expected_base!r} to {(base_ref, base_sha)!r}")
    builder_token, holds = _extract_pr_labels(payload.get("labels"), require_single=require_single_builder)
    if expected_builder_token is not None and builder_token != expected_builder_token:
        raise RuntimeError(f"PR #{pr_number} builder label changed from {expected_builder_token!r} to {builder_token!r}")
    pr_floor_at = max(_parse_iso_utc(payload.get("created_at"), field="PR created_at"), _parse_iso_utc(payload.get("updated_at"), field="PR updated_at"))
    raw_m = payload.get("mergeable")
    return (raw_m if isinstance(raw_m, bool) else None), decisions._compact(payload.get("mergeable_state")).lower(), bool(payload.get("draft")), (base_ref, base_sha), decisions._compact(payload.get("title"), 200) or f"PR #{pr_number}", builder_token, holds, pr_floor_at


def fetch_gate_status(repo: str, head_sha: str, *, token: str = "", timeout: float = 30.0, deadline: float | None = None, monotonic_fn: Callable[[], float] = time.monotonic) -> tuple[str, str, datetime | None, int | None]:
    trusted_bots = _trusted_gate_bots()
    raw = _gh_api_json("GET", f"/repos/{repo}/commits/{head_sha}/statuses?per_page=100", token=token, paginate=True, timeout=timeout, deadline=deadline, monotonic_fn=monotonic_fn)
    if not isinstance(raw, list):
        raise RuntimeError(f"unexpected commit statuses payload for {head_sha}")
    entries = [item for pg in raw for item in pg] if (raw and all(isinstance(pg, list) for pg in raw)) else raw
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


def _is_fresh_status(status_at: datetime | None, status_id: int | None, min_updated_at: datetime | None, pre_post_status_id: int | None) -> bool:
    return (min_updated_at is None or (status_at is not None and status_at >= min_updated_at)) and (pre_post_status_id is None or (status_id is not None and status_id > pre_post_status_id))


def _is_unique_pr_for_sha(repo: str, pr_number: int, head_sha: str, *, token: str = "") -> bool:
    raw = _gh_api_json("GET", f"/repos/{repo}/commits/{head_sha}/pulls?per_page=100", token=token)
    return isinstance(raw, list) and 0 < len(raw) < 100 and all(isinstance(p, Mapping) and p.get("number") == pr_number for p in raw)


def wait_for_gate(repo: str, pr_number: int, head_sha: str, *, expected_base: tuple[str, str] | None = None, expected_builder_token: str | None = None, min_updated_at: datetime | None = None, pre_post_status_id: int | None = None, require_mergeable: bool = False, token: str = "", timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS, interval: float = DEFAULT_WAIT_INTERVAL_SECONDS, sleep_fn: Callable[[float], None] | None = None, monotonic_fn: Callable[[], float] | None = None) -> str:
    sleep_cb, monotonic_cb = sleep_fn or time.sleep, monotonic_fn or time.monotonic
    deadline, last_err = monotonic_cb() + timeout, f"timed out waiting for {GATE_STATUS_CONTEXT} on {head_sha}"
    while True:
        if deadline - monotonic_cb() <= 0:
            raise RuntimeError(last_err)
        mergeable, m_state, is_draft, _, _, _, _, _ = require_open_pr_at_sha(repo, pr_number, head_sha, expected_base=expected_base, expected_builder_token=expected_builder_token, require_single_builder=require_mergeable, token=token, deadline=deadline, monotonic_fn=monotonic_cb)
        if require_mergeable and (is_draft or mergeable is False or m_state == "dirty"):
            raise RuntimeError(f"PR #{pr_number} is not mergeable (draft={is_draft}, state={m_state or 'unknown'})")
        state, desc, status_at, status_id = fetch_gate_status(repo, head_sha, token=token, deadline=deadline, monotonic_fn=monotonic_cb)
        remaining, fresh = deadline - monotonic_cb(), _is_fresh_status(status_at, status_id, min_updated_at, pre_post_status_id)
        if remaining >= 0 and state == "success" and fresh and (not require_mergeable or (mergeable is True and m_state == "clean")):
            return "success"
        stale = ", stale pre-decision status" if (state == "success" and not fresh) else ""
        extra = f", mergeable_state={m_state or 'unknown'}" if require_mergeable else ""
        last_err = f"timed out waiting for {GATE_STATUS_CONTEXT} on {head_sha} (last state: {state}{stale}{extra}{f': {desc}' if desc else ''})"
        if remaining <= 0:
            raise RuntimeError(last_err)
        sleep_cb(min(interval, remaining))


def merge_pr(repo: str, pr_number: int, head_sha: str, *, expected_base: tuple[str, str] | None = None, expected_builder_token: str | None = None, min_updated_at: datetime | None = None, pre_post_status_id: int | None = None, decision_id: str = "", token: str = "") -> str:
    mergeable, m_state, is_draft, _, pr_title, builder_token, holds, _ = require_open_pr_at_sha(repo, pr_number, head_sha, expected_base=expected_base, expected_builder_token=expected_builder_token, require_single_builder=True, token=token)
    if is_draft or mergeable is not True or m_state != "clean" or holds:
        raise RuntimeError(f"PR #{pr_number} is not ready to merge (draft={is_draft}, mergeable={mergeable}, state={m_state or 'unknown'}{f', holds={sorted(holds)}' if holds else ''})")
    gate_state, gate_desc, status_at, status_id = fetch_gate_status(repo, head_sha, token=token)
    if gate_state != "success" or not _is_fresh_status(status_at, status_id, min_updated_at, pre_post_status_id):
        raise RuntimeError(f"PR #{pr_number} {GATE_STATUS_CONTEXT} is no longer passing (state={gate_state}{f': {gate_desc}' if gate_desc else ''})")
    body = {"merge_method": "squash", "sha": head_sha, "commit_title": f"{pr_title} (#{pr_number})", "commit_message": f"Merged via code-mower decide ({decision_id or 'owner'}).\n\nCODE_MOWER_BUILDER:{builder_token}"}
    payload = _gh_api_json("PUT", f"/repos/{repo}/pulls/{pr_number}/merge", token=token, body=body)
    if not isinstance(payload, Mapping) or payload.get("merged") is not True:
        msg = decisions._compact(payload.get("message") if isinstance(payload, Mapping) else "", 200)
        raise RuntimeError(f"PR #{pr_number} merge was not confirmed{f': {msg}' if msg else ''}")
    return decisions._validate_head_sha(str(payload.get("sha") or ""))


def run_post_wait_merge(repo: str, pr_number: int, head_sha: str, body: str, *, decision_id: str, merge: bool, token: str, timeout: float, interval: float) -> tuple[str, str, str, bool, str]:
    target_sha = head_sha or decisions._fetch_pr_head_sha(repo, pr_number, token=token)
    _, _, _, base_pin, _, builder_token, _, pr_floor_at = require_open_pr_at_sha(repo, pr_number, target_sha, require_single_builder=merge, token=token)
    pre_state, _, pre_status_at, pre_status_id = fetch_gate_status(repo, target_sha, token=token)
    already_green = pre_state == "success" and pre_status_at is not None and pre_status_at >= pr_floor_at and _is_unique_pr_for_sha(repo, pr_number, target_sha, token=token)
    expected_builder, stage = (builder_token if merge else None), "post decision comment"
    try:
        posted = _gh_api_json("POST", f"/repos/{repo}/issues/{pr_number}/comments", token=token, body={"body": body})
        url = decisions._validate_comment_url(posted)
        posted_at = _parse_iso_utc(posted.get("created_at") if isinstance(posted, Mapping) else None, field="comment created_at")
        min_at, req_after_id = (pr_floor_at, None) if already_green else (max(pr_floor_at, posted_at), pre_status_id)
        stage = f"wait for {GATE_STATUS_CONTEXT} after posting {url}"
        gate_status = wait_for_gate(repo, pr_number, target_sha, expected_base=base_pin, expected_builder_token=expected_builder, min_updated_at=min_at, pre_post_status_id=req_after_id, require_mergeable=merge, token=token, timeout=timeout, interval=interval)
        if not merge:
            return url, target_sha, gate_status, False, ""
        stage = f"merge PR #{pr_number} after {GATE_STATUS_CONTEXT} succeeded"
        merge_sha = merge_pr(repo, pr_number, target_sha, expected_base=base_pin, expected_builder_token=expected_builder, min_updated_at=min_at, pre_post_status_id=req_after_id, decision_id=decision_id, token=token)
    except Exception as exc:
        raise RuntimeError(f"failed to {stage}: {exc}") from exc
    return url, target_sha, gate_status, True, merge_sha
