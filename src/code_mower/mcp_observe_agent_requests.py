"""Read-only Phase 1 Observe MCP engines for code_mower.agentRequest.v1 (schema 1.1)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import os
from pathlib import Path
from typing import Any

from . import agent_requests as ar, config as cm_config, decisions, doctor_fleet, fleet_exec, mcp_observe_workspace as ws
from .mcp_observe_tools import _gh_get_json

AGENT_COORD_SCHEMA_VERSION, OBSERVE_CAPABILITY_CLASS = "1.1", "observe"
MAX_INBOX_THREADS_PER_REPO, MAX_COMMENT_PAGES = 50, 5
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


def _fetch_pr_head_sha(repo: str, number: int) -> tuple[str | None, bool]:
    try:
        pr_obj = _gh_get_json(f"repos/{repo}/pulls/{number}")
        head = pr_obj.get("head") if isinstance(pr_obj, Mapping) else None
        sha, ok = ar._norm_sha40(head.get("sha") if isinstance(head, Mapping) else None, required=True)
        return (sha, False) if ok else (None, True)
    except Exception:  # noqa: BLE001
        return None, True


def _default_thread_fetcher(repo: str, number: int) -> dict[str, Any]:
    issue = _gh_get_json(f"repos/{repo}/issues/{number}")
    if not isinstance(issue, Mapping) or issue.get("number") != number:
        raise RuntimeError("unexpected issue payload from GitHub API")
    target_type = "pr" if isinstance(issue.get("pull_request"), Mapping) else "issue"
    exp_cnt = issue["comments"] if type(issue.get("comments")) is int and issue["comments"] >= 0 else None
    body_bad = issue.get("body") is not None and not isinstance(issue.get("body"), str)
    comments, truncated = _fetch_issue_comments_bounded(repo, number, expected_count=exp_cnt)
    head_sha, sha_trunc = _fetch_pr_head_sha(repo, number) if target_type == "pr" else (None, False)
    return {"repo": repo, "number": number, "target_type": target_type, "state": issue.get("state") or "unknown", "title": issue.get("title") or "", "body": issue.get("body") if not body_bad else None, "user": issue.get("user"), "created_at": issue.get("created_at"), "current_head_sha": head_sha, "comments": comments, "truncated": truncated or sha_trunc or body_bad}


def _default_repo_threads_fetcher(repo: str) -> dict[str, Any]:
    raw = _gh_get_json(f"repos/{repo}/issues?state=all&sort=updated&direction=desc&per_page=100")
    if not isinstance(raw, list):
        raise RuntimeError("unexpected issues list payload from GitHub API")
    valid = [it for it in raw if isinstance(it, Mapping) and type(it.get("number")) is int and 1 <= it["number"] < 2**53]
    list_truncated = len(raw) >= 100 or len(valid) > MAX_INBOX_THREADS_PER_REPO or len(valid) < len(raw)
    threads: list[dict[str, Any]] = []
    for item in valid[:MAX_INBOX_THREADS_PER_REPO]:
        num, target_type = item["number"], ("pr" if isinstance(item.get("pull_request"), Mapping) else "issue")
        body_bad = item.get("body") is not None and not isinstance(item.get("body"), str)
        body = item.get("body") if isinstance(item.get("body"), str) else ""
        has_body_marker = ar.MARKER_BASE_PREFIX in body
        exp_cnt = item["comments"] if type(item.get("comments")) is int and item["comments"] >= 0 else None
        try:
            comments, c_trunc = ([], False) if exp_cnt == 0 else _fetch_issue_comments_bounded(repo, num, expected_count=exp_cnt)
        except Exception as exc:  # noqa: BLE001
            threads.append({"repo": repo, "number": num, "target_type": target_type, "error": ws.sanitize_untrusted_text(str(exc) or exc.__class__.__name__, max_chars=120), "truncated": True})
            continue
        has_marker = has_body_marker or any(ar.MARKER_BASE_PREFIX in str(c.get("body") or "") for c in comments)
        head_sha, sha_trunc = (_fetch_pr_head_sha(repo, num) if (target_type == "pr" and has_marker) else (None, False))
        threads.append({"repo": repo, "number": num, "target_type": target_type, "state": item.get("state") or "unknown", "title": item.get("title") or "", "body": body if has_body_marker else None, "user": item.get("user"), "created_at": item.get("created_at"), "current_head_sha": head_sha, "comments": comments, "truncated": c_trunc or sha_trunc or body_bad})
    return {"threads": threads, "truncated": list_truncated}


def _load_repo_default_branch_policy(repo: str, *, registry: ws.FleetCloneRegistry, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None) -> tuple[Mapping[str, Any] | None, str]:
    """Return `(policy_mapping_or_none, status)` where status is `ok`, `error`, or `unavailable`."""
    if policy_fetcher is not None:
        try:
            pol = policy_fetcher(repo)
        except Exception:  # noqa: BLE001
            return None, "error"
        return (pol, "ok") if (pol is None or isinstance(pol, Mapping)) else (None, "error")
    from . import mcp_observe_provenance, mcp_observe_registry
    candidates = [*([workspace_root] if workspace_root is not None else ()), *(c.resolved_path for c in registry.clones_for_repo(repo) if c.valid and c.resolved_path is not None)]
    eff_bounds: list[Path | str] | None = ([*allowed_roots, *registry.all_valid_clone_paths()] if allowed_roots is not None else None)
    seen, had_error, resolved_pol, auth_sets = set(), False, None, set()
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
        resolved_pol = pol
    if had_error or len(auth_sets) > 1:
        return None, "error"
    return (resolved_pol, "ok") if auth_sets else (None, "unavailable")


def resolve_trusted_authors(repo: str, *, registry: ws.FleetCloneRegistry, policy_config: Mapping[str, Any] | None = None, extra_trusted: Iterable[str] | None = None) -> frozenset[str]:
    """Fail-closed trusted GitHub author set for one repository."""
    cands = [repo.split("/", 1)[0], *(decisions.decision_authorities_from_config(policy_config) if isinstance(policy_config, Mapping) else ()), *(e.github_actor for e in registry.agents.values() if e.github_actor), *(a for a in (extra_trusted or ()) if isinstance(a, str))]
    return _valid_logins(cands)


def _trusted_for_repo(repo: str, *, registry: ws.FleetCloneRegistry, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None) -> tuple[frozenset[str], str]:
    if trusted_authors is not None:
        return frozenset(a.strip().lower() for a in trusted_authors if isinstance(a, str) and a.strip()), "ok"
    pol, status = _load_repo_default_branch_policy(repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher)
    return resolve_trusted_authors(repo, registry=registry, policy_config=pol), status


def _normalize_thread(repo: str, raw: Mapping[str, Any], *, expected_number: int | None = None) -> dict[str, Any]:
    num = expected_number if expected_number is not None else raw.get("number")
    if type(num) is not int or not (1 <= num < 2**53):
        raise ValueError("thread entry missing valid positive integer number")
    raw_type = str(raw.get("target_type") or raw.get("type") or ("pr" if isinstance(raw.get("pull_request"), Mapping) else "issue")).strip().lower()
    target_type = raw_type if raw_type in ar.VALID_TARGET_TYPES else "issue"
    raw_head = raw.get("current_head_sha") if raw.get("current_head_sha") is not None else (raw["head"].get("sha") if isinstance(raw.get("head"), Mapping) else None)
    head_sha, head_ok = ar._norm_sha40(raw_head, required=False)
    truncated = bool(raw.get("truncated") or raw.get("coverage_truncated") or not head_ok)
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
    return {"repo": repo, "number": num, "target_type": target_type, "thread_state": ws.sanitize_untrusted_text(raw.get("state") or "unknown", max_chars=24).lower() or "unknown", "title": ws.frame_untrusted_data(raw.get("title") or "", source="github_thread_title", max_chars=160), "url": f"https://github.com/{repo}/{'pull' if target_type == 'pr' else 'issues'}/{num}", "current_head_sha": head_sha, "comments": comments, "truncated": truncated}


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


def _serialize_request(req: ar.ReconstructedAgentRequest, *, thread: Mapping[str, Any]) -> dict[str, Any]:
    return {**req.to_dict(), "thread_title": thread["title"], "thread_state": thread["thread_state"], "url": thread["url"], "head_sha_status": _head_sha_status(req, thread["current_head_sha"])}


def mower_agent_inbox(*, agent_id: str | None = None, repo: str | None = None, state: str | None = None, fleet_config: Path | str | None = None, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, repo_threads_fetcher: Callable[[str], Any] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None) -> dict[str, Any]:
    """Read-only inbox of code_mower.agentRequest.v1 items across one repo or the fleet."""
    norm_agent = _validate_ident(agent_id, ar._SAFE_AGENT_ID_RE, lower=True, err="agent_id must be a safe agent_id or canonical vendor_family")
    explicit_repo, state_filter = (_validate_repo(repo) if repo is not None else None), _validate_state_filter(state)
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

    items, failed_repos, offline, truncated, policy_unresolved = [], [], False, False, False
    threads_scanned = failed_threads = rejected_untrusted = invalid_markers = deduplicated = 0
    for target_repo in target_repos:
        repo_trusted, pol_status = _trusted_for_repo(target_repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher, trusted_authors=norm_trusted)
        policy_unresolved = policy_unresolved or pol_status == "error"
        try:
            raw_resp = _default_repo_threads_fetcher(target_repo) if repo_threads_fetcher is None else repo_threads_fetcher(target_repo)
            raw_threads = raw_resp.get("threads") if isinstance(raw_resp, Mapping) else raw_resp
            truncated = truncated or (isinstance(raw_resp, Mapping) and bool(raw_resp.get("truncated")))
            if not isinstance(raw_threads, Sequence) or isinstance(raw_threads, (str, bytes)):
                raise RuntimeError("invalid threads list response")
        except Exception:  # noqa: BLE001
            failed_repos.append(target_repo)
            offline = True
            continue
        repo_rejected = 0
        for raw_t in raw_threads:
            if not isinstance(raw_t, Mapping) or raw_t.get("error"):
                failed_threads, truncated = failed_threads + 1, True
                continue
            try:
                norm_t = _normalize_thread(target_repo, raw_t)
            except ValueError:
                failed_threads, truncated = failed_threads + 1, True
                continue
            threads_scanned += 1
            truncated = truncated or bool(norm_t["truncated"])
            recon = ar.reconstruct_agent_requests(norm_t["comments"], repo=target_repo, target_type=norm_t["target_type"], target_number=norm_t["number"], trusted_authors=repo_trusted, current_head_sha=norm_t["current_head_sha"], agents=registry.agents)
            repo_rejected += recon.rejected_untrusted_count
            invalid_markers, deduplicated = invalid_markers + len(recon.invalid_markers), deduplicated + recon.deduplicated_count
            truncated = truncated or any(m.reason == "invalid_comment_entry" for m in recon.invalid_markers) or (norm_t["target_type"] == "pr" and bool(recon.requests) and norm_t["current_head_sha"] is None)
            for req in recon.requests:
                if (norm_agent is None or (req.to_vendor_family == norm_agent if filter_mode == "vendor_family" else req.to_agent == norm_agent)) and (state_filter == "all" or (req.state not in ar.TERMINAL_STATES if state_filter == "open" else req.state == state_filter)):
                    items.append(_serialize_request(req, thread=norm_t))
        rejected_untrusted += repo_rejected
        policy_unresolved = policy_unresolved or (pol_status == "unavailable" and repo_rejected > 0)

    items.sort(key=lambda it: (_STATE_PRIORITY.get(it["state"], 99), it["repo"], it["target"]["number"], it["request_id"]))
    degraded_cfg = _has_agent_cfg_degradation(registry.warnings) or (explicit_repo is None and not used_env_repos and any(w in _REPO_CFG_DEGRADED for w in registry.warnings))
    reason = cfg_err or ("offline" if failed_repos else ("thread_fetch_failed" if failed_threads else ("no_repos_configured" if not target_repos else ("fleet_config_degraded" if degraded_cfg else ("policy_unresolved" if policy_unresolved else ("truncated" if truncated else None))))))
    complete = reason is None
    coverage = {"complete": complete, "repos_requested": len(target_repos), "repos_scanned": len(target_repos) - len(failed_repos), "failed_repos": failed_repos, "threads_scanned": threads_scanned, "failed_threads": failed_threads, "truncated": truncated, **({"reason": reason} if reason else {})}
    filters = {"agent_id": norm_agent, "filter_mode": filter_mode, "repo": explicit_repo, "state": state_filter, "matched_agent": ({"agent_id": matched.agent_id, "vendor_family": matched.vendor_family, "harness": matched.harness, "github_actor": matched.github_actor} if matched else None)}
    md = [f"### Agent Inbox ({len(items)} request(s), state: `{state_filter}`" + (f", target: `{_safe_md(norm_agent, max_chars=64)}`" if norm_agent else "") + ")"]
    if not complete:
        md.append(f"- **Coverage incomplete** (`coverage.complete: false`, reason: `{_safe_md(reason or 'incomplete', max_chars=64)}`). Do not treat this result as an all-clear.")
    for it in items[:20]:
        anom = f", anomalies: {', '.join(it['anomalies'])}" if it["anomalies"] else ""
        md.append(f"- `{it['repo']}#{it['target']['number']}` `{_safe_md(it['request_id'], max_chars=64)}` (`{it['verb']}` -> `{_safe_md(it['to_agent'], max_chars=64)}`, state: `{it['state']}`, `{it['identity_assurance']}`{anom}) `[untrusted title: {_safe_md(it['thread_title']['text'], max_chars=80)}]` — {it['url']}")
    if len(items) > 20:
        md.append(f"- ... ({len(items) - 20} more request(s) omitted from markdown)")
    if rejected_untrusted or invalid_markers:
        md.append(f"- Diagnostics: rejected_untrusted={rejected_untrusted}, invalid_markers={invalid_markers}")
    return _envelope({"offline": offline, "coverage": coverage, "filters": filters, "count": len(items), "rejected_untrusted_count": rejected_untrusted, "invalid_marker_count": invalid_markers, "deduplicated_count": deduplicated, "items": items}, "\n".join(md))


def mower_request_status(*, repo: str, number: int, request_id: str | None = None, fleet_config: Path | str | None = None, workspace_root: Path | None = None, allowed_roots: Sequence[Path | str] | None = None, thread_fetcher: Callable[[str, int], Mapping[str, Any] | None] | None = None, policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None, trusted_authors: Iterable[str] | None = None) -> dict[str, Any]:
    """Reconstruct exact lifecycle state, ack/response trail, anomalies, and exact-HEAD validity."""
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

    repo_trusted, pol_status = _trusted_for_repo(safe_repo, registry=registry, workspace_root=workspace_root, allowed_roots=allowed_roots, policy_fetcher=policy_fetcher, trusted_authors=trusted_authors)
    recon = ar.reconstruct_agent_requests(norm_t["comments"], repo=safe_repo, target_type=norm_t["target_type"], target_number=num, trusted_authors=repo_trusted, current_head_sha=norm_t["current_head_sha"], agents=registry.agents)
    all_items = [_serialize_request(req, thread=norm_t) for req in recon.requests]
    items = [it for it in all_items if it["request_id"] == norm_rid] if norm_rid is not None else all_items
    selected = items[0] if len(items) == 1 else None
    top_state = selected["state"] if selected is not None else ("multiple" if len(items) > 1 else None)
    top_assurance = selected["identity_assurance"] if selected is not None else ("actor_bound_tier_1" if items and all(it["identity_assurance"] == "actor_bound_tier_1" for it in items) else ("advisory_tier_0" if items else None))
    top_head_valid = selected["head_sha_status"]["valid"] if selected is not None else (all(it["head_sha_status"]["valid"] for it in items) if items else None)
    pol_bad = pol_status == "error" or (pol_status == "unavailable" and recon.rejected_untrusted_count > 0)
    truncated = bool(norm_t["truncated"]) or any(m.reason == "invalid_comment_entry" for m in recon.invalid_markers)
    reasons = [*([registry.error] if registry.error else ()), *(["fleet_config_degraded"] if _has_agent_cfg_degradation(registry.warnings) else ()), *(["policy_unresolved"] if pol_bad else ()), *(["truncated"] if truncated else ()), *(["missing_head_sha"] if norm_t["target_type"] == "pr" and norm_t["current_head_sha"] is None else ())]
    complete = not reasons
    coverage = {"complete": complete, "comments_scanned": len(norm_t["comments"]), "truncated": truncated, **({"reason": reasons[0], "reasons": reasons} if reasons else {})}
    md = [f"### Request Status ({safe_repo}#{num}, `{norm_t['target_type']}`)", f"- Title: `[untrusted title: {_safe_md(norm_t['title']['text'], max_chars=100)}]` | HEAD: `{norm_t['current_head_sha'] or 'n/a'}`"]
    if not complete:
        md.append(f"- **Coverage incomplete** (`coverage.complete: false`, reason: `{_safe_md(reasons[0], max_chars=64)}`). Do not treat this result as an all-clear.")
    for it in items[:10]:
        anom = f", anomalies: {', '.join(it['anomalies'])}" if it["anomalies"] else ""
        md.append(f"- `{_safe_md(it['request_id'], max_chars=64)}` (`{it['verb']}` -> `{_safe_md(it['to_agent'], max_chars=64)}`): state=`{it['state']}`, assurance=`{it['identity_assurance']}`, exact_head_valid=`{str(it['head_sha_status']['valid']).lower()}`, trail={len(it['records'])}{anom}")
    if len(items) > 10:
        md.append(f"- ... ({len(items) - 10} more request(s) omitted from markdown)")
    if not items:
        md.append("- No matching `code_mower.agentRequest.v1` records found.")
    if recon.rejected_untrusted_count or recon.invalid_markers:
        md.append(f"- Diagnostics: rejected_untrusted={recon.rejected_untrusted_count}, invalid_markers={len(recon.invalid_markers)}")
    md.append(f"- Thread: {norm_t['url']}")
    return _envelope({"repo": safe_repo, "number": num, "target_type": norm_t["target_type"], "thread_state": norm_t["thread_state"], "thread_title": norm_t["title"], "url": norm_t["url"], "current_head_sha": norm_t["current_head_sha"], "request_id": norm_rid, "found": bool(items), "offline": False, "coverage_complete": complete, "coverage": coverage, "state": top_state, "identity_assurance": top_assurance, "exact_head_valid": top_head_valid, "anomalies": sorted({a for it in items for a in it["anomalies"]}), "request": selected, "requests": items, "invalid_markers": [m.to_dict() for m in recon.invalid_markers], "rejected_untrusted_count": recon.rejected_untrusted_count, "deduplicated_count": recon.deduplicated_count}, "\n".join(md))
