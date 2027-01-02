"""Read-only Phase 1 Observe MCP engines for code_mower.agentRequest.v1 (schema 1.1)."""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from . import agent_requests as ar, config as cm_config, decisions, doctor_fleet, fleet_exec, mcp_observe_workspace as ws
from .mcp_observe_tools import (
    _FAILING_CHECK_CONCLUSIONS, _OWNER_HOLD_LABELS, _TRUSTED_GATE_CREATORS,
    _check_run_matches_pr, _gh_get_json, _is_trusted_audit_check_run, build_owner_next_action,
)

AGENT_COORD_SCHEMA_VERSION, OBSERVE_CAPABILITY_CLASS = "1.1", "observe"
DEFAULT_ADVISORY_STALL_THRESHOLD_MINUTES, DEFAULT_IMPLEMENTATION_STALL_THRESHOLD_MINUTES = 60, 120
DEFAULT_ESCALATION_THRESHOLDS_MINUTES: Mapping[str, int] = {
    **{v: DEFAULT_ADVISORY_STALL_THRESHOLD_MINUTES for v in ar.ADVISORY_VERBS},
    "implement": DEFAULT_IMPLEMENTATION_STALL_THRESHOLD_MINUTES, "fix": DEFAULT_IMPLEMENTATION_STALL_THRESHOLD_MINUTES,
}
_PENDING_CHECK_STATUSES = frozenset({"queued", "in_progress", "pending", "waiting", "requested"})
_VALID_CHECK_RUN_STATUSES = _PENDING_CHECK_STATUSES | frozenset({"completed"})
_VALID_CHECK_RUN_CONCLUSIONS = _FAILING_CHECK_CONCLUSIONS | frozenset({"success", "neutral", "skipped", "stale"})
_VALID_STATUS_STATES = frozenset({"pending", "failure", "error", "success"})
_GATE_CONTEXTS, _GATE_CONTEXT_PREFIXES = frozenset({"code-mower/gate", "code-mower/gate-shadow"}), ("code-mower/gate/", "code-mower/gate-shadow/")
_OWNER_HOLD_DESC_PREFIXES = (
    "owner action required", "owner-sitting", "owner sitting", "owner-decision", "owner decision",
    "owner-hold", "owner hold", "protected path", "protected-path", "needs owner", "needs-owner",
    "manual approval", "p2 round limit",
)
_P2_CAP_OWNER_HOLD_RE = re.compile(
    r"^p2 cap \d+/\d+ reached(?:\s+on protected path\b|[^;]*;\s*owner (?:check-in|decision) required\b)"
)
MAX_INBOX_THREADS_PER_REPO, MAX_INBOX_THREADS_PER_REPO_LIMIT, MAX_COMMENT_PAGES = 50, 100, 5
MAX_INBOX_PAGES_PER_PHASE, MAX_INBOX_PAGES_PER_CALL, _GITHUB_ISSUES_PER_PAGE = 20, 5, 100
MAX_REPO_DIAGNOSTICS, MAX_DIAGNOSTIC_THREAD_NUMBERS, MAX_DIAGNOSTIC_INVALID_REASONS, MAX_MARKDOWN_DIAGNOSTIC_REPOS = 25, 10, 10, 10
MAX_CURSOR_ENTRIES, MAX_CURSOR_CHARS = 100, 8192
_CURSOR_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,8192}\Z")
_CURSOR_KEYS, _CURSOR_PHASES = frozenset({"v", "entries"}), frozenset({"open", "closed"})
VALID_INBOX_STATES = frozenset({"open", "all", *ar.KIND_TO_STATE.values(), "ambiguous_claim", "stale_head_sha", "invalid"})
_STATE_PRIORITY: Mapping[str, int] = {
    "needs_owner": 0, "ambiguous_claim": 1, "stale_head_sha": 2, "invalid": 3, "requested": 4,
    "acknowledged": 5, "in_progress": 6, "responded": 7, "resolved": 8, "declined": 9, "superseded": 10, "cancelled": 11,
}
_AGENT_CFG_EXACT = frozenset({"invalid_agents_section", "agents_truncated", "invalid_agent_id"})
_REPO_CFG_DEGRADED = frozenset({"invalid_repos_section", "invalid_repo_entry_in_fleet_config"})


def _has_agent_cfg_degradation(warnings: Sequence[str]) -> bool:
    return any(w in _AGENT_CFG_EXACT or w.startswith(("invalid_agent_entry:", "duplicate_agent_id:")) for w in warnings)
def _safe_md(raw: Any, *, max_chars: int = 120) -> str:
    return ws.sanitize_untrusted_text(raw, max_chars=max_chars).replace("`", "'").replace("[", "(").replace("]", ")")
def _valid_logins(raw_logins: Iterable[str]) -> frozenset[str]:
    return frozenset(n for raw in raw_logins if (n := raw.strip().lower()) != "todo_owner_login" and cm_config.SAFE_GITHUB_LOGIN_RE.fullmatch(n))
def _validate_repo(repo: Any) -> str:
    if not isinstance(repo, str) or repo != repo.strip() or ".." in repo:
        raise ValueError("repo must be a valid owner/repo slug")
    try:
        return fleet_exec.validate_repo(repo)
    except fleet_exec.RunnerError as exc:
        raise ValueError(str(exc)) from None
def _validate_number(number: Any) -> int:
    if type(number) is not int or not (1 <= number < 2**53):
        raise ValueError("number must be a positive integer")
    return number
def _validate_ident(raw: Any, rx: Any, *, lower: bool, err: str) -> str | None:
    if raw is None:
        return None
    if (cleaned := ar._clean_ident(raw, rx, lower=lower)) is None:
        raise ValueError(err)
    return cleaned
def _validate_state_filter(state: Any) -> str:
    if state is None:
        return "open"
    if not isinstance(state, str) or (norm := state.strip().lower()) not in VALID_INBOX_STATES:
        raise ValueError(f"state must be one of: {', '.join(sorted(VALID_INBOX_STATES))}")
    return norm
def _validate_max_threads(raw: Any) -> int:
    if raw is None:
        return MAX_INBOX_THREADS_PER_REPO
    if type(raw) is not int or not (1 <= raw <= MAX_INBOX_THREADS_PER_REPO_LIMIT):
        raise ValueError(f"max_threads_per_repo must be an integer between 1 and {MAX_INBOX_THREADS_PER_REPO_LIMIT}")
    return raw
def _encode_inbox_cursor(entries: Sequence[tuple[int, str, str, int, int]]) -> str | None:
    if not entries or len(entries) > MAX_CURSOR_ENTRIES:
        return None
    raw = json.dumps({"v": 1, "entries": [[i, r, p, pg, off] for i, r, p, pg, off in entries]}, separators=(",", ":"), sort_keys=True).encode("utf-8")
    tok = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return tok if len(tok) <= MAX_CURSOR_CHARS else None
def _decode_inbox_cursor(cursor: Any) -> list[tuple[int, str, str, int, int]] | None:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not _CURSOR_TOKEN_RE.fullmatch(cursor):
        raise ValueError("cursor must be a valid opaque pagination token")
    try:
        padded = cursor + ("=" * ((-len(cursor)) % 4))
        decoded = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8")
        obj = json.loads(decoded, object_pairs_hook=ws._no_dup_json_pairs, parse_constant=lambda t: (_ for _ in ()).throw(ValueError(t)))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("cursor must be a valid opaque pagination token") from None
    if not isinstance(obj, dict) or set(obj) != _CURSOR_KEYS or type(obj["v"]) is not int or obj["v"] != 1:
        raise ValueError("cursor payload has invalid schema")
    raw_entries = obj["entries"]
    if not isinstance(raw_entries, list) or not (1 <= len(raw_entries) <= MAX_CURSOR_ENTRIES):
        raise ValueError("cursor payload has invalid entries")
    parsed, seen_idx = [], set()
    for ent in raw_entries:
        if not isinstance(ent, list) or len(ent) != 5:
            raise ValueError("cursor entry has invalid shape")
        repo_idx, repo, phase, page, offset = ent
        if type(repo_idx) is not int or not (0 <= repo_idx < 10_000) or repo_idx in seen_idx:
            raise ValueError("cursor entry has invalid repo_index")
        if not isinstance(phase, str) or phase not in _CURSOR_PHASES or type(page) is not int or not (1 <= page <= MAX_INBOX_PAGES_PER_PHASE):
            raise ValueError("cursor entry has invalid phase or page")
        if type(offset) is not int or not (0 <= offset < _GITHUB_ISSUES_PER_PAGE):
            raise ValueError("cursor entry has invalid offset")
        seen_idx.add(repo_idx)
        parsed.append((repo_idx, _validate_repo(repo), phase, page, offset))
    return parsed
def _envelope(payload: dict[str, Any], markdown: str) -> dict[str, Any]:
    return {"schema_version": AGENT_COORD_SCHEMA_VERSION, "capability_class": OBSERVE_CAPABILITY_CLASS, "read_only": True, "grants_execution_authority": False, "grants_merge_authority": False, **payload, "markdown": markdown}


def _fetch_issue_comments_bounded(repo: str, number: int, *, expected_count: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    comments, seen_ids, truncated = [], set(), expected_count is None
    for page in range(1, MAX_COMMENT_PAGES + 1):
        raw = _gh_get_json(f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}")
        if not isinstance(raw, list):
            raise RuntimeError("unexpected comments payload from GitHub API")
        for c in raw:
            if not isinstance(c, Mapping) or not isinstance(c.get("body"), str) or (cid := c.get("id")) is None or cid in seen_ids:
                truncated = True
                continue
            seen_ids.add(cid)
            comments.append(dict(c))
        if len(raw) < 100:
            break
        truncated = truncated or page == MAX_COMMENT_PAGES
    return comments, truncated or (expected_count is not None and len(comments) < expected_count)


def _pos_int(v: Any) -> bool:
    return type(v) is int and v >= 1
def _valid_creator(c: Any) -> bool:
    return isinstance(c, Mapping) and isinstance(c.get("login"), str) and bool(c["login"].strip())
def _is_valid_pr_ref(p: Any) -> bool:
    if not (isinstance(p, Mapping) and _pos_int(p.get("number"))):
        return False
    if "base" in p and not (isinstance(p["base"], Mapping) and isinstance(repo := p["base"].get("repo"), Mapping) and _pos_int(repo.get("id"))):
        return False
    return "head" not in p or (isinstance(p["head"], Mapping) and ar._norm_sha40(p["head"].get("sha"), required=("sha" in p["head"]))[1])
def _pr_refs_match(prs: Sequence[Mapping[str, Any]], pr_number: int | None, head_sha: str, repo_id: int | None) -> bool:
    return pr_number is not None and any(p["number"] == pr_number and (repo_id is None or not isinstance(p.get("base"), Mapping) or p["base"]["repo"]["id"] == repo_id) and (not isinstance(p.get("head"), Mapping) or p["head"].get("sha") is None or ar._norm_sha40(p["head"].get("sha"), required=True) == (head_sha, True)) for p in prs)
def _is_valid_check_run(cr: Any) -> bool:
    if not (isinstance(cr, Mapping) and isinstance(cr.get("name"), str) and (name := cr["name"].strip().lower()) and isinstance(cr.get("status"), str) and (st := cr["status"].strip().lower()) in _VALID_CHECK_RUN_STATUSES):
        return False
    is_audit = name.startswith("code-mower/audit/")
    if not ar._norm_sha40(cr.get("head_sha"), required=True)[1] or ("required" in cr and type(cr["required"]) is not bool) or ("id" in cr and not _pos_int(cr["id"])):
        return False
    if any(cr.get(k) is not None and not ar._parse_iso_dt(cr.get(k))[2] for k in ("started_at", "completed_at")) or (cr.get("creator") is not None and not _valid_creator(cr["creator"])):
        return False
    if (cs := cr.get("check_suite")) is not None and not (isinstance(cs, Mapping) and _pos_int(cs.get("id"))):
        return False
    out = cr.get("output")
    if out is not None and not (isinstance(out, Mapping) and all(out.get(k) is None or isinstance(out.get(k), str) for k in ("title", "summary"))):
        return False
    if (app := cr.get("app")) is not None:
        slug_ok = isinstance(app, Mapping) and isinstance(app.get("slug"), str) and bool(app["slug"].strip())
        if not isinstance(app, Mapping) or not ((slug_ok if is_audit else (app.get("slug") is None or slug_ok)) and (app.get("id") is None or _pos_int(app.get("id"))) and (app.get("slug") is not None or app.get("id") is not None)):
            return False
    elif is_audit:
        return False
    if "pull_requests" in cr and (not isinstance(cr["pull_requests"], list) or any(not _is_valid_pr_ref(p) for p in cr["pull_requests"])):
        return False
    concl = cr.get("conclusion")
    return (isinstance(concl, str) and concl.strip().lower() in _VALID_CHECK_RUN_CONCLUSIONS) if st == "completed" else (concl is None and cr.get("completed_at") is None)
def _is_valid_status(st: Any) -> bool:
    if not (isinstance(st, Mapping) and isinstance(st.get("context"), str) and (ctx := st["context"].strip().lower()) and isinstance(st.get("state"), str) and st["state"].strip().lower() in _VALID_STATUS_STATES):
        return False
    if ("required" in st and type(st["required"]) is not bool) or (st.get("description") is not None and not isinstance(st.get("description"), str)) or ("id" in st and not _pos_int(st["id"])) or not ar._norm_sha40(st.get("sha"), required=("sha" in st))[1] or any(st.get(k) is not None and not ar._parse_iso_dt(st.get(k))[2] for k in ("created_at", "updated_at")):
        return False
    creator = st.get("creator")
    is_cm_ctx = ctx in _GATE_CONTEXTS or ctx.startswith((*_GATE_CONTEXT_PREFIXES, "code-mower/audit/"))
    return _valid_creator(creator) if is_cm_ctx else (creator is None or _valid_creator(creator))
def _fetch_pr_meta(repo: str, number: int) -> tuple[str | None, int | None, bool]:
    try:
        pr_obj = _gh_get_json(f"repos/{repo}/pulls/{number}")
        if not isinstance(pr_obj, Mapping):
            return None, None, True
        sha, ok = ar._norm_sha40(pr_obj["head"].get("sha") if isinstance(pr_obj.get("head"), Mapping) else None, required=True)
        base_repo = pr_obj["base"].get("repo") if isinstance(pr_obj.get("base"), Mapping) else None
        repo_id = base_repo["id"] if isinstance(base_repo, Mapping) and _pos_int(base_repo.get("id")) else None
        return (sha, repo_id, False) if ok else (None, repo_id, True)
    except Exception:  # noqa: BLE001
        return None, None, True
def _fetch_pr_head_sha(repo: str, number: int) -> tuple[str | None, bool]:
    return _fetch_pr_meta(repo, number)[0::2]  # type: ignore[return-value]
def _fetch_pr_check_runs(repo: str, head_sha: str) -> tuple[list[dict[str, Any]] | None, bool]:
    try:
        raw = _gh_get_json(f"repos/{repo}/commits/{head_sha}/check-runs?filter=all&per_page=100")
        if not isinstance(raw, Mapping) or not isinstance(raw.get("check_runs"), list):
            return None, True
        parsed, bad = _extract_check_runs_list(raw, expected_sha=head_sha)
        total_ok = type(raw.get("total_count")) is int and raw["total_count"] == len(raw["check_runs"])
        return ([dict(cr) for cr in parsed], bad or not total_ok or len(raw["check_runs"]) >= 100) if parsed is not None else (None, True)
    except Exception:  # noqa: BLE001
        return None, True
def _fetch_pr_observation(repo: str, head_sha: str) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, bool]:
    check_runs, cr_trunc = _fetch_pr_check_runs(repo, head_sha)
    try:
        raw = _gh_get_json(f"repos/{repo}/commits/{head_sha}/statuses?per_page=100")
        parsed, bad = _extract_statuses_list(raw, expected_sha=head_sha) if isinstance(raw, list) else (None, True)
        statuses, st_trunc = ([dict(st) for st in parsed], bad or len(raw) >= 100) if parsed is not None else (None, True)
    except Exception:  # noqa: BLE001
        statuses, st_trunc = None, True
    return check_runs, statuses, cr_trunc or st_trunc
def _norm_thread_state(raw_state: Any) -> tuple[str, bool]:
    st = raw_state.strip().lower() if isinstance(raw_state, str) and raw_state.strip().lower() in {"open", "closed"} else "unknown"
    return st, st == "unknown"
def _hydrate_pr_obs(repo: str, num: int, *, is_pr: bool, state_str: str, has_marker: bool, always_meta: bool) -> tuple[str | None, int | None, list[dict[str, Any]] | None, list[dict[str, Any]] | None, bool]:
    head_sha, repo_id, sha_trunc = _fetch_pr_meta(repo, num) if (is_pr and (always_meta or has_marker)) else (None, None, False)
    check_runs, statuses, obs_trunc = _fetch_pr_observation(repo, head_sha) if (is_pr and head_sha and has_marker and state_str != "closed") else (None, None, False)
    return head_sha, repo_id, check_runs, statuses, sha_trunc or obs_trunc


def _default_thread_fetcher(repo: str, number: int) -> dict[str, Any]:
    issue = _gh_get_json(f"repos/{repo}/issues/{number}")
    if not isinstance(issue, Mapping) or issue.get("number") != number:
        raise RuntimeError("unexpected issue payload from GitHub API")
    target_type = "pr" if isinstance(issue.get("pull_request"), Mapping) else "issue"
    state_str, state_bad = _norm_thread_state(issue.get("state"))
    exp_cnt = issue["comments"] if type(issue.get("comments")) is int and issue["comments"] >= 0 else None
    body_bad = issue.get("body") is not None and not isinstance(issue.get("body"), str)
    body_str = issue.get("body") if not body_bad and isinstance(issue.get("body"), str) else ""
    comments, truncated = _fetch_issue_comments_bounded(repo, number, expected_count=exp_cnt)
    has_marker = ar.MARKER_BASE_PREFIX in body_str or any(ar.MARKER_BASE_PREFIX in str(c.get("body") or "") for c in comments)
    labels_bad = state_str != "closed" and not isinstance(issue.get("labels"), list)
    head_sha, repo_id, check_runs, statuses, pr_trunc = _hydrate_pr_obs(repo, number, is_pr=target_type == "pr", state_str=state_str, has_marker=has_marker, always_meta=True)
    return {"repo": repo, "repo_id": repo_id, "number": number, "target_type": target_type, "state": state_str, "title": issue.get("title") or "", "labels": issue.get("labels"), "body": issue.get("body") if not body_bad else None, "user": issue.get("user"), "created_at": issue.get("created_at"), "updated_at": issue.get("updated_at"), "current_head_sha": head_sha, "check_runs": check_runs, "statuses": statuses, "comments": comments, "truncated": truncated or pr_trunc or state_bad or body_bad or labels_bad}


def _hydrate_repo_issue_thread(repo: str, item: Mapping[str, Any]) -> dict[str, Any]:
    num, target_type = item["number"], ("pr" if isinstance(item.get("pull_request"), Mapping) else "issue")
    state_str, state_bad = _norm_thread_state(item.get("state"))
    body_bad = item.get("body") is not None and not isinstance(item.get("body"), str)
    body = item.get("body") if isinstance(item.get("body"), str) else ""
    has_body_marker = ar.MARKER_BASE_PREFIX in body
    exp_cnt = item["comments"] if type(item.get("comments")) is int and item["comments"] >= 0 else None
    try:
        comments, c_trunc = ([], False) if exp_cnt == 0 else _fetch_issue_comments_bounded(repo, num, expected_count=exp_cnt)
    except Exception as exc:  # noqa: BLE001
        return {"repo": repo, "number": num, "target_type": target_type, "error": ws.sanitize_untrusted_text(str(exc) or exc.__class__.__name__, max_chars=120), "truncated": True}
    has_marker = has_body_marker or any(ar.MARKER_BASE_PREFIX in str(c.get("body") or "") for c in comments)
    labels_bad = state_str != "closed" and not isinstance(item.get("labels"), list)
    head_sha, repo_id, check_runs, statuses, pr_trunc = _hydrate_pr_obs(repo, num, is_pr=target_type == "pr", state_str=state_str, has_marker=has_marker, always_meta=False)
    return {"repo": repo, "repo_id": repo_id, "number": num, "target_type": target_type, "state": state_str, "title": item.get("title") or "", "labels": item.get("labels"), "body": body if has_body_marker else None, "user": item.get("user"), "created_at": item.get("created_at"), "updated_at": item.get("updated_at"), "current_head_sha": head_sha, "check_runs": check_runs, "statuses": statuses, "comments": comments, "truncated": c_trunc or pr_trunc or state_bad or body_bad or labels_bad}


def _default_repo_threads_fetcher(repo: str, *, max_threads: int = MAX_INBOX_THREADS_PER_REPO, start_phase: str = "open", start_page: int = 1, start_offset: int = 0) -> dict[str, Any]:
    threads: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    open_scanned = closed_scanned = pages_fetched = 0
    list_truncated = has_more_pages = partial_offline = False
    next_position: tuple[str, int, int] | None = None

    def _consume(item: Any, *, phase_override: str | None = None) -> bool:
        nonlocal list_truncated, open_scanned, closed_scanned
        if not isinstance(item, Mapping) or type(item.get("number")) is not int or not (1 <= item["number"] < 2**53) or item["number"] in seen_numbers:
            list_truncated = True
            return False
        seen_numbers.add(item["number"])
        hydrated = _hydrate_repo_issue_thread(repo, item)
        if "error" not in hydrated:
            is_open = (phase_override == "open") if phase_override is not None else (str(item.get("state") or "").lower() == "open")
            open_scanned, closed_scanned = open_scanned + int(is_open), closed_scanned + int(not is_open)
        threads.append(hydrated)
        return True

    if start_phase == "open" and start_page == 1 and start_offset == 0:
        probe = _gh_get_json(f"repos/{repo}/issues?state=all&sort=created&direction=desc&per_page={_GITHUB_ISSUES_PER_PAGE}&page=1")
        if not isinstance(probe, list):
            raise RuntimeError("unexpected issues list payload from GitHub API")
        if len(probe) < _GITHUB_ISSUES_PER_PAGE and len(probe) <= max_threads:
            for item in sorted(probe, key=lambda it: 0 if isinstance(it, Mapping) and str(it.get("state") or "").lower() == "open" else 1):
                _consume(item)
            return {"threads": threads, "truncated": list_truncated, "has_more": False, "partial_offline": False, "next_position": None, "open_threads_scanned": open_scanned, "closed_threads_scanned": closed_scanned}
        list_truncated = True

    phases, remaining = (("open", "closed") if start_phase == "open" else ("closed",)), max_threads
    for phase_idx, phase in enumerate(phases):
        page, offset = (start_page, start_offset) if phase_idx == 0 else (1, 0)
        while True:
            if page > MAX_INBOX_PAGES_PER_PHASE:
                list_truncated, has_more_pages, next_position = True, True, (("closed", 1, 0) if phase == "open" else None)
                break
            if remaining <= 0 or pages_fetched >= MAX_INBOX_PAGES_PER_CALL:
                list_truncated, has_more_pages, next_position = True, True, (phase, page, offset)
                break
            pages_fetched += 1
            try:
                raw = _gh_get_json(f"repos/{repo}/issues?state={phase}&sort=created&direction=desc&per_page={_GITHUB_ISSUES_PER_PAGE}&page={page}")
                if not isinstance(raw, list):
                    raise RuntimeError("unexpected issues list payload from GitHub API")
            except Exception:  # noqa: BLE001
                if pages_fetched == 1:
                    raise
                list_truncated, has_more_pages, partial_offline, next_position = True, True, True, (phase, page, offset)
                break
            raw_len, consumed_in_page = len(raw), 0
            page_slice = [] if offset > raw_len else raw[offset:]
            list_truncated = list_truncated or offset > raw_len
            for item in page_slice:
                if remaining <= 0:
                    break
                consumed_in_page += 1
                if _consume(item, phase_override=phase):
                    remaining -= 1
            next_offset = offset + consumed_in_page
            if next_offset < raw_len:
                list_truncated, has_more_pages, next_position = True, True, (phase, page, next_offset)
                break
            if raw_len >= _GITHUB_ISSUES_PER_PAGE:
                page, offset = page + 1, 0
                if page > MAX_INBOX_PAGES_PER_PHASE or remaining <= 0 or pages_fetched >= MAX_INBOX_PAGES_PER_CALL:
                    list_truncated, has_more_pages = True, True
                    next_position = (("closed", 1, 0) if phase == "open" else None) if page > MAX_INBOX_PAGES_PER_PHASE else (phase, page, 0)
                    break
                continue
            break
        if has_more_pages:
            break
    return {"threads": threads, "truncated": list_truncated, "has_more": has_more_pages, "partial_offline": partial_offline, "next_position": next_position, "open_threads_scanned": open_scanned, "closed_threads_scanned": closed_scanned}


def _load_repo_policy_consensus(repo: str, *, registry: ws.FleetCloneRegistry, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None) -> tuple[Mapping[str, Any] | None, str, frozenset[str] | None, str]:
    """Return `(auth_policy_or_none, auth_status, required_checks_or_none, req_checks_status)`."""
    if policy_fetcher is not None:
        try:
            pol = policy_fetcher(repo)
        except Exception:  # noqa: BLE001
            return None, "error", None, "error"
        if pol is not None and not isinstance(pol, Mapping):
            return None, "error", None, "error"
        req_checks, req_ok = _policy_required_checks(pol)
        return pol, "ok", (req_checks if req_ok else None), ("ok" if req_ok else "error")
    from . import mcp_observe_provenance, mcp_observe_registry
    candidates = [*([workspace_root] if workspace_root is not None else ()), *(c.resolved_path for c in registry.clones_for_repo(repo) if c.valid and c.resolved_path is not None)]
    eff_bounds: list[Path | str] | None = ([*allowed_roots, *registry.all_valid_clone_paths()] if allowed_roots is not None else None)
    seen, had_error, req_err, resolved_pol, auth_sets, req_sets = set(), False, False, None, set(), set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        bounds = eff_bounds if eff_bounds is not None else [cand]
        git_top, git_dir, common_dir, ws_err = mcp_observe_provenance._validate_git_workspace(cand, allowed_roots=bounds, enforce_metadata_safety=True)
        if ws_err is not None or git_top is None or git_dir is None:
            had_error = True
            continue
        detected = ws.detect_repo_slug_readonly(git_top)
        if detected is None or detected.lower() != repo.lower():
            continue
        _, base_sha = mcp_observe_provenance._resolve_base_commit(git_top, None, allowed_roots=bounds, _git_dir=git_dir, _common_dir=common_dir)
        if not base_sha:
            had_error = True
            continue
        try:
            pol = mcp_observe_registry._load_default_branch_policy_dict(git_top, allowed_roots=bounds, policy_sha=base_sha)
        except Exception:  # noqa: BLE001
            had_error = True
            continue
        auth_sets.add(_valid_logins(decisions.decision_authorities_from_config(pol) if isinstance(pol, Mapping) else ()))
        rc, rc_ok = _policy_required_checks(pol)
        req_err = req_err or (not rc_ok)
        req_sets.add(rc)
        resolved_pol = pol
    if had_error or len(auth_sets) > 1:
        return None, "error", None, "error"
    if not auth_sets:
        return None, "unavailable", None, "unavailable"
    if req_err or len(req_sets) > 1:
        agreed = sorted(next(iter(auth_sets)))
        return ({"decisions": {"authorities": agreed}} if agreed else None), "ok", None, "error"
    return resolved_pol, "ok", next(iter(req_sets)), "ok"


def _load_repo_default_branch_policy(repo: str, *, registry: ws.FleetCloneRegistry, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None) -> tuple[Mapping[str, Any] | None, str]:
    """Return `(policy_mapping_or_none, status)` where status is `ok`, `error`, or `unavailable`."""
    return _load_repo_policy_consensus(repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher)[:2]
def resolve_trusted_authors(repo: str, *, registry: ws.FleetCloneRegistry, policy_config: Mapping[str, Any] | None = None, extra_trusted: Iterable[str] | None = None) -> frozenset[str]:
    """Fail-closed trusted GitHub author set for one repository."""
    cands = [repo.split("/", 1)[0], *(decisions.decision_authorities_from_config(policy_config) if isinstance(policy_config, Mapping) else ()), *(e.github_actor for e in registry.agents.values() if e.github_actor), *(a for a in (extra_trusted or ()) if isinstance(a, str))]
    return _valid_logins(cands)
def _policy_required_checks(policy_config: Mapping[str, Any] | None) -> tuple[frozenset[str] | None, bool]:
    try:
        rc = cm_config.branch_protection_from_config(policy_config).required_checks
    except ValueError:
        return None, False
    return (None, True) if rc == "auto" else (frozenset(c.lower() for c in rc), True)
def _trusted_for_repo(repo: str, *, registry: ws.FleetCloneRegistry, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None) -> tuple[frozenset[str], str, frozenset[str] | None]:
    pol, auth_status, req_checks, req_status = _load_repo_policy_consensus(repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher)
    if trusted_authors is not None:
        return frozenset(a.strip().lower() for a in trusted_authors if isinstance(a, str) and a.strip()), ("error" if req_status == "error" else "ok"), req_checks
    return resolve_trusted_authors(repo, registry=registry, policy_config=pol), ("error" if (auth_status == "error" or req_status == "error") else auth_status), req_checks
def _obs_dedup_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    if type(eid := entry.get("id")) is int:
        return ("id", eid)
    if "name" in entry:
        app, cs = entry.get("app"), entry.get("check_suite")
        app_key = str(app.get("slug") or app.get("id") or "").strip().lower() if isinstance(app, Mapping) else ""
        suite_key = str(cs["id"]) if isinstance(cs, Mapping) and _pos_int(cs.get("id")) else ""
        return ("cr", str(entry.get("name") or "").strip().lower(), app_key, suite_key, str(entry.get("head_sha") or "").strip().lower(), str(entry.get("status") or "").strip().lower(), str(entry.get("conclusion") or "").strip().lower(), str(entry.get("started_at") or ""), str(entry.get("completed_at") or ""))
    return ("st", str(entry.get("context") or "").strip().lower(), str(entry.get("sha") or "").strip().lower(), str(entry.get("state") or "").strip().lower(), str(entry.get("updated_at") or ""), str(entry.get("created_at") or ""))
def _filter_valid_unique(seq: Sequence[Any], validator: Callable[[Any], bool], *, expected_sha: str | None = None, sha_key: str = "head_sha") -> tuple[list[Mapping[str, Any]], bool]:
    items, seen, bad = [], set(), False
    for entry in seq:
        if not validator(entry) or (expected_sha and entry.get(sha_key) is not None and ar._norm_sha40(entry.get(sha_key), required=True) != (expected_sha, True)) or (key := _obs_dedup_key(entry)) in seen:
            bad = True
            continue
        seen.add(key)
        items.append(entry)
    return items, bad
def _extract_check_runs_list(raw: Any, *, expected_sha: str | None = None) -> tuple[list[Mapping[str, Any]] | None, bool]:
    if raw is None:
        return None, False
    if isinstance(raw, Mapping) and isinstance(raw.get("check_runs"), list):
        items, bad = _filter_valid_unique(raw["check_runs"], _is_valid_check_run, expected_sha=expected_sha, sha_key="head_sha")
        total = raw.get("total_count")
        return items, bad or (total is not None and (type(total) is not int or total < 0 or total != len(items)))
    return _filter_valid_unique(raw, _is_valid_check_run, expected_sha=expected_sha, sha_key="head_sha") if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else (None, True)
def _extract_statuses_list(raw: Any, *, expected_sha: str | None = None) -> tuple[list[Mapping[str, Any]] | None, bool]:
    if raw is None:
        return None, False
    return _filter_valid_unique(raw, _is_valid_status, expected_sha=expected_sha, sha_key="sha") if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else (None, True)
def _extract_labels(raw: Any) -> tuple[tuple[str, ...], bool]:
    if raw is None:
        return (), False
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return (), True
    names = [norm for it in raw if isinstance(n := (it if isinstance(it, str) else (it.get("name") if isinstance(it, Mapping) else None)), str) and (norm := n.strip().lower())]
    return tuple(dict.fromkeys(names)), len(names) < len(raw)


def _normalize_thread(repo: str, raw: Mapping[str, Any], *, expected_number: int | None = None) -> dict[str, Any]:
    num = expected_number if expected_number is not None else raw.get("number")
    if type(num) is not int or not (1 <= num < 2**53):
        raise ValueError("thread entry missing valid positive integer number")
    raw_type = str(raw.get("target_type") or raw.get("type") or ("pr" if isinstance(raw.get("pull_request"), Mapping) else "issue")).strip().lower()
    target_type = raw_type if raw_type in ar.VALID_TARGET_TYPES else "issue"
    raw_head = raw.get("current_head_sha") if raw.get("current_head_sha") is not None else (raw["head"].get("sha") if isinstance(raw.get("head"), Mapping) else None)
    head_sha, head_ok = ar._norm_sha40(raw_head, required=False)
    raw_rid = raw.get("repo_id")
    if type(raw_rid) is not int or raw_rid < 1:
        base_repo = raw["base"].get("repo") if isinstance(raw.get("base"), Mapping) else None
        raw_rid = base_repo["id"] if isinstance(base_repo, Mapping) and type(base_repo.get("id")) is int and base_repo["id"] >= 1 else None
    raw_pushed = raw.get("head_pushed_at") if "head_pushed_at" in raw else raw.get("latest_commit_at")
    pushed_str, _, pushed_ok = ar._parse_iso_dt(raw_pushed)
    raw_upd = raw.get("body_updated_at") if "body_updated_at" in raw else raw.get("updated_at")
    upd_str, _, upd_ok = ar._parse_iso_dt(raw_upd)
    check_runs, cr_bad = _extract_check_runs_list(raw.get("check_runs"), expected_sha=head_sha)
    statuses, st_bad = _extract_statuses_list(raw.get("statuses"), expected_sha=head_sha)
    labels, lbl_bad = _extract_labels(raw.get("labels"))
    raw_req = raw.get("required_checks")
    req_checks = frozenset(c.strip().lower() for c in raw_req if isinstance(c, str) and c.strip()) if isinstance(raw_req, Sequence) and not isinstance(raw_req, (str, bytes)) else None
    req_bad = raw_req is not None and (req_checks is None or any(not isinstance(c, str) or not c.strip() for c in raw_req))
    truncated = bool(raw.get("truncated") or raw.get("coverage_truncated") or not head_ok or not pushed_ok or not upd_ok or cr_bad or st_bad or lbl_bad or req_bad)
    raw_comments, comments = raw.get("comments"), []
    if raw_comments is not None:
        if not isinstance(raw_comments, Sequence) or isinstance(raw_comments, (str, bytes)):
            truncated = True
        else:
            comments = [c for c in raw_comments if isinstance(c, Mapping) and isinstance(c.get("body"), str)]
            truncated = truncated or len(comments) < len(raw_comments)
    raw_body = raw.get("body")
    if isinstance(raw_body, str) and ar.MARKER_BASE_PREFIX in raw_body and not any(c.get("id") == 0 for c in comments):
        user = raw.get("user") if isinstance(raw.get("user"), Mapping) else ({"login": raw["author"]} if isinstance(raw.get("author"), str) else {})
        comments = [{"id": 0, "user": user, "body": raw_body, "created_at": raw.get("created_at")}, *comments]
    return {"repo": repo, "repo_id": raw_rid, "number": num, "target_type": target_type, "thread_state": ws.sanitize_untrusted_text(raw.get("state") or "unknown", max_chars=24).lower() or "unknown", "labels": labels, "title": ws.frame_untrusted_data(raw.get("title") or "", source="github_thread_title", max_chars=160), "url": f"https://github.com/{repo}/{'pull' if target_type == 'pr' else 'issues'}/{num}", "current_head_sha": head_sha, "head_pushed_at": pushed_str if pushed_ok else None, "body_updated_at": upd_str if upd_ok else None, "check_runs": check_runs, "statuses": statuses, "required_checks": req_checks, "comments": comments, "truncated": truncated}


def _resolve_now_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(timezone.utc)
def _safe_parse_utc(raw: Any) -> datetime | None:
    _, dt, ok = ar._parse_iso_dt(raw)
    try:
        return dt.astimezone(timezone.utc) if (ok and dt is not None) else None
    except (OverflowError, ValueError):
        return None
def _passive_owner_url(thread: Mapping[str, Any]) -> str:
    if thread.get("target_type") == "pr":
        rid = thread.get("repo_id")
        return build_owner_next_action(repo_id=rid if _pos_int(rid) else thread["repo"], pr_number=thread["number"])["url"]
    return str(thread["url"])
def _record_timestamp_utc(rec: ar.AgentRequestRecord, *, limit: datetime, body_updated_at: datetime | None = None) -> datetime | None:
    if type(rec.comment_id) is int and rec.comment_id == 0:
        body_limit = min(limit, body_updated_at + timedelta(minutes=5)) if (body_updated_at is not None and body_updated_at < limit) else limit
        comment_dt, marker_dt = _safe_parse_utc(rec.comment_created_at), _safe_parse_utc(rec.created_at)
        if marker_dt is not None and marker_dt <= body_limit and (comment_dt is None or marker_dt >= comment_dt):
            return marker_dt
        return comment_dt if (comment_dt is not None and comment_dt <= limit) else (marker_dt if (marker_dt is not None and marker_dt <= body_limit) else None)
    for raw_ts in (rec.comment_created_at, rec.created_at):
        if (dt := _safe_parse_utc(raw_ts)) is not None and dt <= limit:
            return dt
    return None
def _latest_activity_timestamp(req: ar.ReconstructedAgentRequest, thread: Mapping[str, Any], *, now_utc: datetime, accepted_check_ts: datetime | None = None) -> datetime | None:
    limit, body_upd = now_utc + timedelta(minutes=5), _safe_parse_utc(thread.get("body_updated_at"))
    source_recs = [r for r in req.records if r.kind == "request"] if req.state == "requested" else list(req.records)
    candidates = [dt for rec in (source_recs or req.records) if (dt := _record_timestamp_utc(rec, limit=limit, body_updated_at=body_upd)) is not None]
    if candidates and thread.get("target_type") == "pr" and req.state in {"requested", "acknowledged", "in_progress"}:
        if (req.target.head_sha is None or thread.get("current_head_sha") != req.target.head_sha) and (pushed_dt := _safe_parse_utc(thread.get("head_pushed_at"))) is not None and pushed_dt <= limit:
            candidates.append(pushed_dt)
        if accepted_check_ts is not None and accepted_check_ts <= limit:
            candidates.append(accepted_check_ts)
    return max(candidates) if candidates else None
def _iso_sort_key(raw: Any, *, limit: datetime | None = None) -> tuple[str, bool]:
    if (dt := _safe_parse_utc(raw)) is None:
        return "", raw is not None
    return ("", True) if (limit is not None and dt > limit) else (dt.isoformat(), False)
def _is_gate_owner_hold_desc(desc: str, *, pr_number: int | None = None) -> bool:
    norm = desc.strip().lower()
    if pr_number is not None and norm.startswith("shared head ("):
        norm = re.sub(rf"^shared head \([^)]*\):\s*#{pr_number}\s+", "", norm, count=1)
    return norm.startswith(_OWNER_HOLD_DESC_PREFIXES) or bool(_P2_CAP_OWNER_HOLD_RE.match(norm))
def _pick_latest(entries: Sequence[tuple[tuple[str, int, str, int], ...]]) -> tuple[tuple[Any, ...], bool]:
    all_ids = all(e[0][1] > 0 for e in entries)
    ts_entries = [e for e in entries if e[0][0]]
    if ts_entries:
        latest = max(ts_entries, key=lambda e: e[0])
        untimed = [e for e in entries if not e[0][0]]
        if all_ids and untimed and (newer_pending := [e for e in untimed if e[1] == "pending" and e[0][1] > latest[0][1]]):
            latest = max(newer_pending, key=lambda e: e[0][1:])
        elif untimed and latest[1] == "passed" and (newer_failed := [e for e in untimed if e[1] == "failed" and (not e[0][2] or e[0][2] >= latest[0][0]) and (not all_ids or e[0][1] > latest[0][1])]):
            latest = max(newer_failed, key=lambda e: e[0][1:])
        ambig = len(entries) > 1 and ((not all_ids and (bool(untimed) or any(e[0][0] == latest[0][0] and e[1] != latest[1] for e in ts_entries))) or any(e[1] != "pending" for e in untimed))
        return latest, ambig
    if all_ids:
        return max(entries, key=lambda e: e[0][1:]), False
    return max(entries, key=lambda e: e[0][2:]), len(entries) > 1
def _analyze_head_checks(*, check_runs: Any, statuses: Any, current_head_sha: str | None, pr_number: int | None, repo_id: int | None = None, required_checks: frozenset[str] | None = None, now_utc: datetime | None = None) -> tuple[bool, bool, bool, bool, datetime | None, bool]:
    """Return `(has_pending_scoped, has_pending_unscoped, has_repeated_same_sha_failure, has_gate_owner_hold, latest_check_started, ambiguous_ordering)`."""
    if not current_head_sha:
        return False, False, False, False, None, False
    grouped: dict[str, list[tuple[tuple[str, int, str, int], str, bool]]] = {}
    cr_list, st_list = _extract_check_runs_list(check_runs, expected_sha=current_head_sha)[0], _extract_statuses_list(statuses, expected_sha=current_head_sha)[0]
    latest_cr_ts, ts_limit = None, (now_utc + timedelta(minutes=5)) if now_utc is not None else None

    def _note_ts(raw_ts: Any) -> None:
        nonlocal latest_cr_ts
        if (sutc := _safe_parse_utc(raw_ts)) is not None and (ts_limit is None or sutc <= ts_limit):
            latest_cr_ts = sutc if (latest_cr_ts is None or sutc > latest_cr_ts) else latest_cr_ts

    ambiguous_ordering = False
    cr_entries: list[tuple[str, str, str, str, str, bool, int, int, str, bool]] = []
    for idx, cr in enumerate(cr_list or ()):
        name = str(cr.get("name") or "").strip().lower()
        if name.startswith("code-mower/audit/"):
            if not _is_trusted_audit_check_run(cr):
                continue
            if pr_number is None or not _check_run_matches_pr(cr, pr_number, current_head_sha):
                prs = cr.get("pull_requests") or ()
                if not (pr_number is not None and prs and all(p["number"] != pr_number for p in prs)):
                    ambiguous_ordering = True
                continue
            if repo_id is not None and any(p["number"] == pr_number and isinstance(p.get("base"), Mapping) and p["base"]["repo"]["id"] != repo_id for p in (cr.get("pull_requests") or ())):
                continue
            is_scoped = True
        elif name in _GATE_CONTEXTS or name.startswith(_GATE_CONTEXT_PREFIXES) or cr.get("required") is False:
            continue
        else:
            prs = cr.get("pull_requests") or ()
            if prs and not _pr_refs_match(prs, pr_number, current_head_sha, repo_id):
                continue
            is_scoped = cr.get("required") is True or (required_checks is not None and bool(name) and name in required_checks)
            if required_checks is not None and not is_scoped:
                continue
        status, concl = str(cr.get("status") or "").strip().lower(), str(cr.get("conclusion") or "").strip().lower()
        outcome = "pending" if status in _PENDING_CHECK_STATUSES else ("" if (status != "completed" or concl == "stale") else ("failed" if concl in _FAILING_CHECK_CONCLUSIONS else "passed"))
        if outcome:
            app, cs = cr.get("app"), cr.get("check_suite")
            app_key = str(app.get("slug") or app.get("id") or "").strip().lower() if isinstance(app, Mapping) else ""
            suite_key = str(cs["id"]) if isinstance(cs, Mapping) and _pos_int(cs.get("id")) else ""
            st_key, st_fut = _iso_sort_key(cr.get("started_at"), limit=ts_limit)
            cp_key, cp_fut = _iso_sort_key(cr.get("completed_at"), limit=ts_limit)
            has_bad_ts = st_fut or cp_fut or (bool(st_key) and bool(cp_key) and cp_key < st_key) or (status != "completed" and cr.get("completed_at") is not None)
            ambiguous_ordering = ambiguous_ordering or has_bad_ts
            cid = cr["id"] if _pos_int(cr.get("id")) else 0
            cr_entries.append((name or str(idx), app_key, suite_key, st_key, cp_key, has_bad_ts, cid, idx, outcome, is_scoped))
            if is_scoped and not has_bad_ts:
                _note_ts(cr.get("started_at") or cr.get("completed_at"))
    name_apps: dict[str, set[str]] = {}
    for nkey, akey, *_ in cr_entries:
        if akey:
            name_apps.setdefault(nkey, set()).add(akey)
    cr_raw_groups: dict[str, list[tuple[str, str, bool, int, int, str, bool]]] = {}
    for nkey, akey, skey, st_key, cp_key, has_bad_ts, cid, idx, outcome, is_scoped in cr_entries:
        eff_app = next(iter(name_apps[nkey])) if (not akey and len(name_apps.get(nkey, ())) == 1) else akey
        cr_raw_groups.setdefault(f"cr:{eff_app}:{skey}:{nkey}", []).append((st_key, cp_key, has_bad_ts, cid, idx, outcome, is_scoped))
    for grp_key, raw_runs in cr_raw_groups.items():
        has_pending = any(r[5] == "pending" for r in raw_runs)
        eff_runs = raw_runs if has_pending else ([r for r in raw_runs if not r[2]] or raw_runs)
        has_valid_start = any(r[0] for r in eff_runs)
        for st_key, cp_key, has_bad_ts, cid, idx, outcome, is_scoped in eff_runs:
            ts_key = "" if has_bad_ts else (st_key if has_valid_start else cp_key)
            grouped.setdefault(grp_key, []).append(((ts_key, cid, "" if has_bad_ts else cp_key, idx), outcome, is_scoped))
    gate_statuses: list[tuple[tuple[str, int, str, int], bool]] = []
    for idx, st in enumerate(st_list or ()):
        ctx, state = str(st.get("context") or "").strip().lower(), str(st.get("state") or "").strip().lower()
        ts_key, ts_fut = _iso_sort_key(st.get("updated_at") or st.get("created_at"), limit=ts_limit)
        ambiguous_ordering = ambiguous_ordering or ts_fut
        okey = (ts_key, st["id"] if _pos_int(st.get("id")) else 0, "", -idx)
        is_trusted_cm = isinstance(st.get("creator"), Mapping) and str(st["creator"].get("login") or "").strip().lower() in _TRUSTED_GATE_CREATORS
        if ctx in _GATE_CONTEXTS or ctx.startswith(_GATE_CONTEXT_PREFIXES):
            if ctx == "code-mower/gate" and is_trusted_cm and state in _VALID_STATUS_STATES:
                gate_statuses.append((okey, state != "success" and _is_gate_owner_hold_desc(str(st.get("description") or ""), pr_number=pr_number)))
            continue
        is_scoped = True if ctx.startswith("code-mower/audit/") else (st.get("required") is True or (required_checks is not None and bool(ctx) and ctx in required_checks))
        if (ctx.startswith("code-mower/audit/") and not is_trusted_cm) or (not ctx.startswith("code-mower/audit/") and (st.get("required") is False or (required_checks is not None and not is_scoped))):
            continue
        outcome = "pending" if state == "pending" else ("failed" if state in {"failure", "error"} else ("passed" if state == "success" else ""))
        if outcome:
            grouped.setdefault(f"st:{ctx or idx}", []).append((okey, outcome, is_scoped))
            if is_trusted_cm:
                _note_ts(st.get("updated_at") or st.get("created_at"))
    gate_latest, gate_ambig = _pick_latest(gate_statuses) if gate_statuses else ((("", 0, "", 0), False), False)
    ambiguous_ordering = ambiguous_ordering or gate_ambig
    has_gate_owner_hold = (any(e[1] for e in gate_statuses) if gate_ambig else bool(gate_latest[1])) if gate_statuses else False
    has_pending_scoped = has_pending_unscoped = has_repeated_failure = False
    for grp_key, runs in grouped.items():
        if grp_key.startswith("cr:") and any(r[1] == "pending" for r in runs):
            for _, out, is_scoped in runs:
                if out == "pending":
                    has_pending_scoped, has_pending_unscoped = has_pending_scoped or is_scoped, has_pending_unscoped or (not is_scoped)
            continue
        (_, latest_outcome, is_scoped), grp_ambig = _pick_latest(runs)
        ambiguous_ordering = ambiguous_ordering or grp_ambig
        if latest_outcome == "pending":
            has_pending_scoped, has_pending_unscoped = has_pending_scoped or is_scoped, has_pending_unscoped or (not is_scoped)
        elif is_scoped and latest_outcome == "failed" and sum(1 for _, out, _ in runs if out == "failed") >= 2:
            has_repeated_failure = True
    return has_pending_scoped, has_pending_unscoped, has_repeated_failure, has_gate_owner_hold, latest_cr_ts, ambiguous_ordering
def _classify_request_escalation(req: ar.ReconstructedAgentRequest, *, thread: Mapping[str, Any], now_utc: datetime, check_runs: Any = None, advisory_thresholds: Mapping[str, int] | None = None, required_checks: frozenset[str] | None = None, head_obs: tuple[bool, bool, bool, bool, datetime | None, bool] | None = None) -> dict[str, Any]:
    """Classify request state into transient vs stalled vs owner-blocked per ADR Section 4."""
    now_norm = _resolve_now_utc(now_utc)
    default_thresh = DEFAULT_ESCALATION_THRESHOLDS_MINUTES.get(req.verb, DEFAULT_ADVISORY_STALL_THRESHOLD_MINUTES)
    raw_thresh = advisory_thresholds.get(req.verb) if isinstance(advisory_thresholds, Mapping) else None
    threshold_minutes = raw_thresh if _pos_int(raw_thresh) else default_thresh
    eff_checks = check_runs if check_runs is not None else thread.get("check_runs")
    is_pr, current_head = thread.get("target_type") == "pr", thread.get("current_head_sha")
    pr_num = thread.get("number") if type(thread.get("number")) is int else None
    repo_id = thread.get("repo_id") if _pos_int(thread.get("repo_id")) else None
    eff_req_checks = thread.get("required_checks") if isinstance(thread.get("required_checks"), frozenset) else required_checks
    has_pend_scoped, has_pend_unscoped, has_repeated_fail, has_gate_hold, accepted_cr_ts, _ = (
        head_obs if head_obs is not None else (_analyze_head_checks(check_runs=eff_checks, statuses=thread.get("statuses"), current_head_sha=current_head, pr_number=pr_num, repo_id=repo_id, required_checks=eff_req_checks, now_utc=now_norm) if is_pr else (False, False, False, False, None, False))
    )
    ref_ts = _latest_activity_timestamp(req, thread, now_utc=now_norm, accepted_check_ts=accepted_cr_ts)
    raw_age_seconds = max(0.0, (now_norm - ref_ts).total_seconds()) if ref_ts is not None else None
    age_minutes = round(raw_age_seconds / 60.0, 2) if raw_age_seconds is not None else None

    def _result(classification: str, reason: str, *, escalate: bool = False) -> dict[str, Any]:
        return {"classification": classification, "reason": reason, "escalate_to_owner": escalate, "age_minutes": age_minutes, "threshold_minutes": threshold_minutes, "passive_next_action_url": _passive_owner_url(thread) if escalate else None}

    if req.state in ar.TERMINAL_STATES:
        return _result("terminal", req.state)
    if str(thread.get("thread_state") or "").lower() == "closed":
        return _result("terminal", "thread_closed")
    labels = set(thread.get("labels") or ())
    blk_reason = next((r for cond, r in (
        (req.state == "needs_owner", "needs_owner"), ("ambiguous_claim" in req.anomalies or req.state == "ambiguous_claim", "ambiguous_claim"),
        ("stale_head_sha" in req.anomalies or req.state == "stale_head_sha" or (is_pr and req.verb not in ar.HEAD_SHA_REQUIRED_VERBS and bool(req.target.head_sha) and bool(current_head) and req.target.head_sha != current_head), "stale_head_sha"),
        (req.state == "invalid", "invalid_request_state"), (bool(labels & _OWNER_HOLD_LABELS) or any("owner-hold" in lb for lb in labels) or (is_pr and has_gate_hold), "owner_hold"),
    ) if cond), None)
    if blk_reason is not None:
        return _result("blocked_needs_owner", blk_reason, escalate=True)
    if is_pr and has_pend_scoped:
        return _result("transient_waiting", "active_ci_or_audit")
    if is_pr and has_repeated_fail:
        return _result("blocked_needs_owner", "repeated_same_sha_failure", escalate=True)
    if is_pr and has_pend_unscoped:
        return _result("transient_waiting", "active_ci_unscoped")
    if req.state == "responded":
        return _result("awaiting_resolution", "responded")
    if raw_age_seconds is None:
        return _result("unknown_age", "missing_timestamp")
    exceeded = raw_age_seconds > threshold_minutes * 60.0
    if req.state == "requested":
        return _result("potentially_stalled", "unacknowledged") if exceeded else _result("waiting_ack", "within_ack_window")
    return _result("potentially_stalled", "inactive_progress") if exceeded else _result("transient_in_progress", "active_progress")
def _format_escalation_md(esc: Mapping[str, Any]) -> str:
    cls, rsn = str(esc["classification"]), str(esc["reason"])
    return f"{cls} ({rsn})" if cls in {"potentially_stalled", "blocked_needs_owner"} else cls


def _head_sha_status(req: ar.ReconstructedAgentRequest, current_head_sha: str | None) -> dict[str, Any]:
    reqd = req.verb in ar.HEAD_SHA_REQUIRED_VERBS
    mk = lambda ok, rsn: {"required": reqd, "valid": ok, "requested_head_sha": req.target.head_sha, "current_head_sha": current_head_sha, "resolved_head_sha": req.resolved_head_sha, "reason": rsn}  # noqa: E731
    if not reqd:
        if req.target.head_sha is None:
            return mk(True, "not_required")
        return mk(False, "unknown_head_sha") if current_head_sha is None else mk(req.target.head_sha == current_head_sha, "matches_current_head" if req.target.head_sha == current_head_sha else "stale_head_sha")
    if "stale_head_sha" in req.anomalies:
        return mk(False, "stale_head_sha")
    if "unknown_head_sha" in req.anomalies or current_head_sha is None:
        return mk(False, "unknown_head_sha")
    if req.verb == "fix" and (req.resolved_head_sha is not None or req.state in {"responded", "resolved"}):
        ok = bool(req.resolved_head_sha and req.resolved_head_sha != req.target.head_sha and req.resolved_head_sha == current_head_sha)
        return mk(ok, "resolved_matches_current_head" if ok else "stale_head_sha")
    ok = req.target.head_sha == current_head_sha
    return mk(ok, "matches_current_head" if ok else ("head_moved_since_request" if req.verb == "fix" else "stale_head_sha"))


def _serialize_request(req: ar.ReconstructedAgentRequest, *, thread: Mapping[str, Any], now_utc: datetime, advisory_thresholds: Mapping[str, int] | None = None, required_checks: frozenset[str] | None = None, head_obs: tuple[bool, bool, bool, bool, datetime | None, bool] | None = None) -> dict[str, Any]:
    return {**req.to_dict(), "thread_title": thread["title"], "thread_state": thread["thread_state"], "url": thread["url"], "head_sha_status": _head_sha_status(req, thread["current_head_sha"]), "escalation": _classify_request_escalation(req, thread=thread, now_utc=now_utc, check_runs=thread.get("check_runs"), advisory_thresholds=advisory_thresholds, required_checks=required_checks, head_obs=head_obs)}


def _format_thread_nums(nums: Sequence[int]) -> str:
    return ", ".join(f"#{n}" for n in nums[:MAX_DIAGNOSTIC_THREAD_NUMBERS])


def _bound_repo_diagnostics(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(entries) <= MAX_REPO_DIAGNOSTICS:
        return sorted(entries, key=lambda d: (d["repo"].lower(), d["repo"]))
    with_reasons = sorted((d for d in entries if d["reasons"]), key=lambda d: (d["repo"].lower(), d["repo"]))
    clean = sorted((d for d in entries if not d["reasons"]), key=lambda d: (d["repo"].lower(), d["repo"]))
    selected = [*with_reasons[:MAX_REPO_DIAGNOSTICS], *clean[:max(0, MAX_REPO_DIAGNOSTICS - len(with_reasons))]]
    return sorted(selected, key=lambda d: (d["repo"].lower(), d["repo"]))


def mower_agent_inbox(*, agent_id: str | None = None, repo: str | None = None, state: str | None = None, cursor: str | None = None, max_threads_per_repo: int | None = None, fleet_config: Path | str | None = None, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, repo_threads_fetcher: Callable[..., Any] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None, now: datetime | None = None, advisory_thresholds: Mapping[str, int] | None = None) -> dict[str, Any]:
    """Read-only inbox of code_mower.agentRequest.v1 items across one repo or the fleet."""
    now_utc = _resolve_now_utc(now)
    norm_agent = _validate_ident(agent_id, ar._SAFE_AGENT_ID_RE, lower=True, err="agent_id must be a safe agent_id or canonical vendor_family")
    explicit_repo, state_filter = (_validate_repo(repo) if repo is not None else None), _validate_state_filter(state)
    eff_max_threads = _validate_max_threads(max_threads_per_repo)
    parsed_cursor = _decode_inbox_cursor(cursor)
    norm_trusted = frozenset(a.strip().lower() for a in trusted_authors if isinstance(a, str) and a.strip()) if trusted_authors is not None else None
    cfg_path = Path(fleet_config).expanduser() if fleet_config is not None else None
    registry = ws.load_fleet_clone_registry(fleet_config=cfg_path)
    filter_mode = ("vendor_family" if (norm_agent in ws._CANONICAL_VENDOR_FAMILIES and norm_agent not in registry.agents) else "agent_id") if norm_agent is not None else None
    matched, cfg_err, used_env_repos = (registry.agent_for_id(norm_agent) if norm_agent else None), registry.error, False
    if explicit_repo is not None:
        target_repos = [explicit_repo]
    elif cfg_path is None and "CODE_MOWER_FLEET_REPOS" in os.environ:
        used_env_repos = True
        try:
            target_repos = doctor_fleet._parse_repo_list(str(os.environ.get("CODE_MOWER_FLEET_REPOS") or "").strip())
        except (ValueError, fleet_exec.RunnerError) as exc:
            target_repos, cfg_err = [], ws.sanitize_untrusted_text(str(exc), max_chars=120) or "invalid_fleet_repos"
    else:
        target_repos = list(registry.repos) if cfg_err is None and registry.repos else []

    if parsed_cursor is not None:
        if repo_threads_fetcher is not None:
            raise ValueError("cursor pagination is not supported with custom repo_threads_fetcher")
        scan_plan: list[tuple[int, str, str, int, int]] = []
        for c_idx, c_repo, c_phase, c_page, c_offset in parsed_cursor:
            if not (0 <= c_idx < len(target_repos)) or target_repos[c_idx].lower() != c_repo.lower():
                raise ValueError("cursor does not match requested repositories")
            scan_plan.append((c_idx, target_repos[c_idx], c_phase, c_page, c_offset))
        is_cursor_continuation = True
    else:
        scan_plan = [(idx, r, "open", 1, 0) for idx, r in enumerate(target_repos)]
        is_cursor_continuation = False

    degraded_cfg = _has_agent_cfg_degradation(registry.warnings) or (explicit_repo is None and not used_env_repos and any(w in _REPO_CFG_DEGRADED for w in registry.warnings))
    cfg_diag_reason = cfg_err or ("fleet_config_degraded" if degraded_cfg else None)
    items, failed_repos, offline, truncated, policy_unresolved, has_more_any = [], [], False, False, False, False
    threads_scanned = failed_threads = rejected_untrusted = invalid_markers = deduplicated = 0
    next_cursor_entries: list[tuple[int, str, str, int, int]] = []
    raw_repo_diagnostics: list[dict[str, Any]] = []
    for repo_idx, target_repo, r_phase, r_page, r_offset in scan_plan:
        repo_trusted, pol_status, repo_req_checks = _trusted_for_repo(target_repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher, trusted_authors=norm_trusted)
        repo_pol_bad = pol_status == "error"
        policy_unresolved = policy_unresolved or repo_pol_bad
        repo_failed_nums: set[int] = set()
        repo_invalid_nums: set[int] = set()
        repo_invalid_reasons: set[str] = set()
        repo_untrusted_nums: set[int] = set()
        repo_threads_scanned = repo_failed_threads = repo_rejected = 0
        repo_truncated = repo_has_more = repo_partial_offline = False
        repo_open_scanned: int | None = None
        repo_closed_scanned: int | None = None
        try:
            raw_resp = _default_repo_threads_fetcher(target_repo, max_threads=eff_max_threads, start_phase=r_phase, start_page=r_page, start_offset=r_offset) if repo_threads_fetcher is None else repo_threads_fetcher(target_repo)
            raw_threads = raw_resp.get("threads") if isinstance(raw_resp, Mapping) else raw_resp
            if not isinstance(raw_threads, Sequence) or isinstance(raw_threads, (str, bytes)):
                raise RuntimeError("invalid threads list response")
            if isinstance(raw_resp, Mapping):
                repo_truncated = bool(raw_resp.get("truncated"))
                repo_has_more = bool(raw_resp["has_more"]) if "has_more" in raw_resp else repo_truncated
                repo_partial_offline = bool(raw_resp.get("partial_offline"))
                if type(raw_resp.get("open_threads_scanned")) is int and raw_resp["open_threads_scanned"] >= 0:
                    repo_open_scanned = raw_resp["open_threads_scanned"]
                if type(raw_resp.get("closed_threads_scanned")) is int and raw_resp["closed_threads_scanned"] >= 0:
                    repo_closed_scanned = raw_resp["closed_threads_scanned"]
                nxt_pos = raw_resp.get("next_position")
                if nxt_pos is not None:
                    repo_has_more, repo_truncated = True, True
                    if repo_threads_fetcher is None and isinstance(nxt_pos, tuple) and len(nxt_pos) == 3:
                        np_phase, np_page, np_offset = nxt_pos
                        if isinstance(np_phase, str) and np_phase in _CURSOR_PHASES and type(np_page) is int and 1 <= np_page <= MAX_INBOX_PAGES_PER_PHASE and type(np_offset) is int and 0 <= np_offset < _GITHUB_ISSUES_PER_PAGE:
                            next_cursor_entries.append((repo_idx, target_repo, np_phase, np_page, np_offset))
                if repo_has_more:
                    repo_truncated = True
            if repo_threads_fetcher is not None:
                raw_threads = sorted(raw_threads, key=lambda t: 0 if isinstance(t, Mapping) and str(t.get("state") or "").lower() == "open" else 1)
            if len(raw_threads) > eff_max_threads:
                raw_threads = raw_threads[:eff_max_threads]
                repo_truncated, repo_has_more = True, True
        except Exception:  # noqa: BLE001
            failed_repos.append(target_repo)
            offline = True
            raw_repo_diagnostics.append({"repo": target_repo, "complete": False, "reasons": ["offline", *([cfg_diag_reason] if cfg_diag_reason else ()), *(["policy_unresolved"] if repo_pol_bad else ())], "threads_scanned": 0, "failed_thread_numbers": [], "invalid_marker_threads": [], "rejected_untrusted_threads": [], "truncated": True})
            continue
        if repo_partial_offline:
            failed_repos.append(target_repo)
            offline, repo_truncated = True, True
        has_more_any = has_more_any or repo_has_more
        for raw_t in raw_threads:
            if not isinstance(raw_t, Mapping) or raw_t.get("error"):
                failed_threads, repo_failed_threads, repo_truncated = failed_threads + 1, repo_failed_threads + 1, True
                if isinstance(raw_t, Mapping) and type(raw_t.get("number")) is int and 1 <= raw_t["number"] < 2**53:
                    repo_failed_nums.add(raw_t["number"])
                continue
            try:
                norm_t = _normalize_thread(target_repo, raw_t)
            except ValueError:
                failed_threads, repo_failed_threads, repo_truncated = failed_threads + 1, repo_failed_threads + 1, True
                if type(raw_t.get("number")) is int and 1 <= raw_t["number"] < 2**53:
                    repo_failed_nums.add(raw_t["number"])
                continue
            threads_scanned, repo_threads_scanned = threads_scanned + 1, repo_threads_scanned + 1
            repo_truncated = repo_truncated or bool(norm_t["truncated"])
            recon = ar.reconstruct_agent_requests(norm_t["comments"], repo=target_repo, target_type=norm_t["target_type"], target_number=norm_t["number"], trusted_authors=repo_trusted, current_head_sha=norm_t["current_head_sha"], agents=registry.agents)
            repo_rejected += recon.rejected_untrusted_count
            if recon.rejected_untrusted_count > 0:
                repo_untrusted_nums.add(norm_t["number"])
            non_untrusted_invalids = [m for m in recon.invalid_markers if m.reason != "untrusted_author"]
            if non_untrusted_invalids:
                repo_invalid_nums.add(norm_t["number"])
                for m in non_untrusted_invalids:
                    if cleaned_r := ws.sanitize_untrusted_text(m.reason, max_chars=48):
                        repo_invalid_reasons.add(cleaned_r)
            invalid_markers, deduplicated = invalid_markers + len(recon.invalid_markers), deduplicated + recon.deduplicated_count
            head_obs = _analyze_head_checks(check_runs=norm_t.get("check_runs"), statuses=norm_t.get("statuses"), current_head_sha=norm_t["current_head_sha"], pr_number=norm_t["number"], repo_id=norm_t["repo_id"] if _pos_int(norm_t.get("repo_id")) else None, required_checks=norm_t["required_checks"] if isinstance(norm_t.get("required_checks"), frozenset) else repo_req_checks, now_utc=now_utc) if (norm_t["target_type"] == "pr" and norm_t["current_head_sha"]) else None
            repo_truncated = repo_truncated or bool(head_obs and head_obs[5]) or any(m.reason == "invalid_comment_entry" for m in recon.invalid_markers) or (norm_t["target_type"] == "pr" and bool(recon.requests) and norm_t["current_head_sha"] is None)
            for req in recon.requests:
                if (norm_agent is None or (req.to_vendor_family == norm_agent if filter_mode == "vendor_family" else req.to_agent == norm_agent)) and (state_filter == "all" or (req.state not in ar.TERMINAL_STATES if state_filter == "open" else req.state == state_filter)):
                    items.append(_serialize_request(req, thread=norm_t, now_utc=now_utc, advisory_thresholds=advisory_thresholds, required_checks=repo_req_checks, head_obs=head_obs))
        rejected_untrusted += repo_rejected
        repo_pol_bad = repo_pol_bad or (pol_status == "unavailable" and repo_rejected > 0)
        policy_unresolved = policy_unresolved or repo_pol_bad
        truncated = truncated or repo_truncated
        repo_cursor_slice = is_cursor_continuation
        repo_reasons = [
            *(["offline"] if repo_partial_offline else ()),
            *(["thread_fetch_failed"] if repo_failed_threads else ()),
            *([cfg_diag_reason] if cfg_diag_reason else ()),
            *(["policy_unresolved"] if repo_pol_bad else ()),
            *(["truncated"] if repo_truncated else ()),
            *(["cursor_continuation"] if repo_cursor_slice else ()),
            *(["invalid_markers"] if repo_invalid_nums else ()),
            *(["rejected_untrusted"] if repo_untrusted_nums else ()),
        ]
        repo_complete = not (repo_partial_offline or repo_failed_threads or cfg_diag_reason or repo_pol_bad or repo_truncated or repo_cursor_slice)
        diag_entry: dict[str, Any] = {
            "repo": target_repo,
            "complete": repo_complete,
            "reasons": repo_reasons,
            "threads_scanned": repo_threads_scanned,
            **({"open_threads_scanned": repo_open_scanned} if repo_open_scanned is not None else {}),
            **({"closed_threads_scanned": repo_closed_scanned} if repo_closed_scanned is not None else {}),
            "failed_thread_numbers": sorted(repo_failed_nums)[:MAX_DIAGNOSTIC_THREAD_NUMBERS],
            "invalid_marker_threads": sorted(repo_invalid_nums)[:MAX_DIAGNOSTIC_THREAD_NUMBERS],
            **({"invalid_marker_reasons": sorted(repo_invalid_reasons)[:MAX_DIAGNOSTIC_INVALID_REASONS]} if repo_invalid_reasons else {}),
            "rejected_untrusted_threads": sorted(repo_untrusted_nums)[:MAX_DIAGNOSTIC_THREAD_NUMBERS],
            "truncated": repo_truncated,
        }
        raw_repo_diagnostics.append(diag_entry)

    items.sort(key=lambda it: (_STATE_PRIORITY.get(it["state"], 99), it["repo"], it["target"]["number"], it["request_id"]))
    total_diag_with_reasons = sum(1 for d in raw_repo_diagnostics if d["reasons"])
    repo_diagnostics = _bound_repo_diagnostics(raw_repo_diagnostics)
    next_cursor = _encode_inbox_cursor(next_cursor_entries)
    reason = cfg_err or ("offline" if failed_repos else ("thread_fetch_failed" if failed_threads else ("no_repos_configured" if not target_repos else ("fleet_config_degraded" if degraded_cfg else ("policy_unresolved" if policy_unresolved else ("truncated" if truncated else ("cursor_continuation" if is_cursor_continuation else None)))))))
    complete = reason is None
    repos_scanned = max(0, len(scan_plan) - len(failed_repos))
    coverage = {"complete": complete, "repos_requested": len(target_repos), "repos_scanned": repos_scanned, "failed_repos": failed_repos, "threads_scanned": threads_scanned, "failed_threads": failed_threads, "truncated": truncated, **({"reason": reason} if reason else {})}
    pagination = {"has_more": (next_cursor is not None) or has_more_any, "next_cursor": next_cursor, "open_threads_first": True, "max_threads_per_repo": eff_max_threads}
    filters = {"agent_id": norm_agent, "filter_mode": filter_mode, "repo": explicit_repo, "state": state_filter, "matched_agent": ({"agent_id": matched.agent_id, "vendor_family": matched.vendor_family, "harness": matched.harness, "github_actor": matched.github_actor} if matched else None)}
    md = [f"### Agent Inbox ({len(items)} request(s), state: `{state_filter}`" + (f", target: `{_safe_md(norm_agent, max_chars=64)}`" if norm_agent else "") + ")"]
    if not complete:
        md.append(f"- **Coverage incomplete** (`coverage.complete: false`, reason: `{_safe_md(reason or 'incomplete', max_chars=64)}`). Do not treat this result as an all-clear.")
    if pagination["has_more"]:
        md.append(f"- Pagination: more threads remain (`has_more: true`, next_cursor: `{next_cursor}`)." if next_cursor else "- Pagination: more threads remain (`has_more: true`, pagination limit reached).")
    for it in items[:20]:
        anom = f", anomalies: {', '.join(it['anomalies'])}" if it["anomalies"] else ""
        esc_str = _format_escalation_md(it["escalation"])
        md.append(f"- `{it['repo']}#{it['target']['number']}` `{_safe_md(it['request_id'], max_chars=64)}` (`{it['verb']}` -> `{_safe_md(it['to_agent'], max_chars=64)}`, state: `{it['state']}`, escalation=`{esc_str}`, `{it['identity_assurance']}`{anom}) `[untrusted title: {_safe_md(it['thread_title']['text'], max_chars=80)}]` — {it['url']}")
    if len(items) > 20:
        md.append(f"- ... ({len(items) - 20} more request(s) omitted from markdown)")
    if rejected_untrusted or invalid_markers:
        md.append(f"- Diagnostics: rejected_untrusted={rejected_untrusted}, invalid_markers={invalid_markers}")
    diag_with_reasons = [d for d in repo_diagnostics if d["reasons"]]
    for d in diag_with_reasons[:MAX_MARKDOWN_DIAGNOSTIC_REPOS]:
        parts = []
        if d["failed_thread_numbers"]:
            parts.append(f"failed: {_format_thread_nums(d['failed_thread_numbers'])}")
        if d["invalid_marker_threads"]:
            parts.append(f"invalid_markers: {_format_thread_nums(d['invalid_marker_threads'])}")
        if d["rejected_untrusted_threads"]:
            parts.append(f"rejected_untrusted: {_format_thread_nums(d['rejected_untrusted_threads'])}")
        detail = f" ({'; '.join(parts)})" if parts else ""
        md.append(f"- Repo diagnostic `{_safe_md(d['repo'], max_chars=100)}`: {', '.join(_safe_md(r, max_chars=32) for r in d['reasons'])}{detail}")
    if total_diag_with_reasons > MAX_MARKDOWN_DIAGNOSTIC_REPOS:
        md.append(f"- ... ({total_diag_with_reasons - MAX_MARKDOWN_DIAGNOSTIC_REPOS} more repo diagnostic(s) omitted from markdown)")
    return _envelope({"offline": offline, "coverage": coverage, "pagination": pagination, "filters": filters, "count": len(items), "rejected_untrusted_count": rejected_untrusted, "invalid_marker_count": invalid_markers, "deduplicated_count": deduplicated, "repo_diagnostics": repo_diagnostics, "items": items}, "\n".join(md))


def mower_request_status(*, repo: str, number: int, request_id: str | None = None, fleet_config: Path | str | None = None, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, thread_fetcher: Callable[[str, int], Mapping[str, Any] | None] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None, now: datetime | None = None, advisory_thresholds: Mapping[str, int] | None = None) -> dict[str, Any]:
    """Reconstruct exact lifecycle state, ack/response trail, anomalies, and exact-HEAD validity."""
    now_utc = _resolve_now_utc(now)
    safe_repo, num = _validate_repo(repo), _validate_number(number)
    norm_rid = _validate_ident(request_id, ar._SAFE_REQUEST_ID_RE, lower=False, err="request_id must be a safe request identifier")
    registry = ws.load_fleet_clone_registry(fleet_config=Path(fleet_config).expanduser() if fleet_config is not None else None)
    try:
        raw_thread = _default_thread_fetcher(safe_repo, num) if thread_fetcher is None else thread_fetcher(safe_repo, num)
        if not isinstance(raw_thread, Mapping):
            raise RuntimeError("thread fetcher returned no data")
        norm_t = _normalize_thread(safe_repo, raw_thread, expected_number=num)
    except Exception as exc:  # noqa: BLE001
        err = ws.sanitize_untrusted_text(str(exc) or exc.__class__.__name__, max_chars=120)
        return _envelope({"repo": safe_repo, "number": num, "request_id": norm_rid, "found": False, "offline": True, "coverage_complete": False, "coverage": {"complete": False, "reason": "offline", "comments_scanned": 0, "truncated": True}, "state": None, "identity_assurance": None, "exact_head_valid": None, "anomalies": [], "request": None, "requests": [], "invalid_markers": [], "rejected_untrusted_count": 0, "deduplicated_count": 0, "error": err}, f"### Request Status ({safe_repo}#{num}) — Offline\n- **Coverage incomplete** (`offline`): {_safe_md(err, max_chars=120)}\n- Thread: https://github.com/{safe_repo}/issues/{num}")

    repo_trusted, pol_status, repo_req_checks = _trusted_for_repo(safe_repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher, trusted_authors=trusted_authors)
    recon = ar.reconstruct_agent_requests(norm_t["comments"], repo=safe_repo, target_type=norm_t["target_type"], target_number=num, trusted_authors=repo_trusted, current_head_sha=norm_t["current_head_sha"], agents=registry.agents)
    head_obs = _analyze_head_checks(check_runs=norm_t.get("check_runs"), statuses=norm_t.get("statuses"), current_head_sha=norm_t["current_head_sha"], pr_number=num, repo_id=norm_t["repo_id"] if _pos_int(norm_t.get("repo_id")) else None, required_checks=norm_t["required_checks"] if isinstance(norm_t.get("required_checks"), frozenset) else repo_req_checks, now_utc=now_utc) if (norm_t["target_type"] == "pr" and norm_t["current_head_sha"]) else None
    all_items = [_serialize_request(req, thread=norm_t, now_utc=now_utc, advisory_thresholds=advisory_thresholds, required_checks=repo_req_checks, head_obs=head_obs) for req in recon.requests]
    items = [it for it in all_items if it["request_id"] == norm_rid] if norm_rid is not None else all_items
    selected = items[0] if len(items) == 1 else None
    top_state = selected["state"] if selected is not None else ("multiple" if len(items) > 1 else None)
    top_assurance = selected["identity_assurance"] if selected is not None else ("actor_bound_tier_1" if items and all(it["identity_assurance"] == "actor_bound_tier_1" for it in items) else ("advisory_tier_0" if items else None))
    top_head_valid = selected["head_sha_status"]["valid"] if selected is not None else (all(it["head_sha_status"]["valid"] for it in items) if items else None)
    pol_bad = pol_status == "error" or (pol_status == "unavailable" and recon.rejected_untrusted_count > 0)
    truncated = bool(norm_t["truncated"]) or bool(head_obs and head_obs[5]) or any(m.reason == "invalid_comment_entry" for m in recon.invalid_markers)
    reasons = [*([registry.error] if registry.error else ()), *(["fleet_config_degraded"] if _has_agent_cfg_degradation(registry.warnings) else ()), *(["policy_unresolved"] if pol_bad else ()), *(["truncated"] if truncated else ()), *(["missing_head_sha"] if norm_t["target_type"] == "pr" and norm_t["current_head_sha"] is None else ())]
    complete = not reasons
    coverage = {"complete": complete, "comments_scanned": len(norm_t["comments"]), "truncated": truncated, **({"reason": reasons[0], "reasons": reasons} if reasons else {})}
    md = [f"### Request Status ({safe_repo}#{num}, `{norm_t['target_type']}`)", f"- Title: `[untrusted title: {_safe_md(norm_t['title']['text'], max_chars=100)}]` | HEAD: `{norm_t['current_head_sha'] or 'n/a'}`"]
    if not complete:
        md.append(f"- **Coverage incomplete** (`coverage.complete: false`, reason: `{_safe_md(reasons[0], max_chars=64)}`). Do not treat this result as an all-clear.")
    for it in items[:10]:
        anom = f", anomalies: {', '.join(it['anomalies'])}" if it["anomalies"] else ""
        esc = it["escalation"]
        esc_str = _format_escalation_md(esc)
        owner_link = f", owner_action: {esc['passive_next_action_url']}" if (esc["escalate_to_owner"] and esc["passive_next_action_url"]) else ""
        md.append(f"- `{_safe_md(it['request_id'], max_chars=64)}` (`{it['verb']}` -> `{_safe_md(it['to_agent'], max_chars=64)}`): state=`{it['state']}`, escalation=`{esc_str}`, assurance=`{it['identity_assurance']}`, exact_head_valid=`{str(it['head_sha_status']['valid']).lower()}`, trail={len(it['records'])}{anom}{owner_link}")
    if len(items) > 10:
        md.append(f"- ... ({len(items) - 10} more request(s) omitted from markdown)")
    if not items:
        md.append("- No matching `code_mower.agentRequest.v1` records found.")
    if recon.rejected_untrusted_count or recon.invalid_markers:
        md.append(f"- Diagnostics: rejected_untrusted={recon.rejected_untrusted_count}, invalid_markers={len(recon.invalid_markers)}")
    md.append(f"- Thread: {norm_t['url']}")
    return _envelope({"repo": safe_repo, "number": num, "target_type": norm_t["target_type"], "thread_state": norm_t["thread_state"], "thread_title": norm_t["title"], "url": norm_t["url"], "current_head_sha": norm_t["current_head_sha"], "request_id": norm_rid, "found": bool(items), "offline": False, "coverage_complete": complete, "coverage": coverage, "state": top_state, "identity_assurance": top_assurance, "exact_head_valid": top_head_valid, "anomalies": sorted({a for it in items for a in it["anomalies"]}), "request": selected, "requests": items, "invalid_markers": [m.to_dict() for m in recon.invalid_markers], "rejected_untrusted_count": recon.rejected_untrusted_count, "deduplicated_count": recon.deduplicated_count}, "\n".join(md))
