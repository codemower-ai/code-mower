"""Rolling blocked-findings PR comment rendering and fail-open synchronization."""
from __future__ import annotations

import logging, re, sys, threading  # noqa: E401
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from .audit_dispatch import AuditVerdictPayload
from .client import GitHubAPIError, GitHubAppClient
from .reconciler import Reconciler

_LOGGER = logging.getLogger("code_mower.github_app.worker_api")
BLOCKED_FINDINGS_MARKER_PREFIX = "CODE_MOWER_BLOCKED_FINDINGS"
MAX_BLOCKED_FINDINGS_COMMENT_CHARS = 16_384
_BLOCKED_FINDINGS_LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_FORBIDDEN_COMMENT_DIRECTIVE_RE = re.compile(r"(?i)^\s*CODE_MOWER_(?:DECISION|AUDIT_VERDICT|BUILDER)\b")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_MENTION_OR_CODE_RE = re.compile(r"`[^`\n|]+`|(?<![A-Za-z0-9_])@(?=[A-Za-z0-9])")
_FINDING_ROW_SEV_RE = re.compile(r"^\|\s*[^|\n]+\|\s*(P[0-3])\s*\|")
_FINDING_SEV_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_TRUNCATION_NOTE = "\n\n*(Findings table truncated for PR comment length; see Check Run for full output.)*"
_COMMENT_SYNC_LOCKS_GUARD = threading.Lock()
_COMMENT_SYNC_LOCKS: dict[tuple[str, int, str], list[Any]] = {}
_COMMENT_SYNC_LATEST: OrderedDict[tuple[str, int, str, str], int] = OrderedDict()
_COMMENT_SYNC_SEQ = 0
_DEFAULT_COMMENT_SYNC_SLOTS = threading.Semaphore(8)
_COMMENT_SYNC_SLOTS = _DEFAULT_COMMENT_SYNC_SLOTS
_DEFER_PR_COMMENT_SYNC = threading.local()

def _resolve_sync_slots() -> threading.Semaphore:
    worker_api = sys.modules.get("code_mower.github_app.worker_api")
    if worker_api is not None and (w_slots := getattr(worker_api, "_COMMENT_SYNC_SLOTS", _DEFAULT_COMMENT_SYNC_SLOTS)) is not _DEFAULT_COMMENT_SYNC_SLOTS:
        return w_slots
    return _COMMENT_SYNC_SLOTS
def _alloc_comment_sync_seq() -> int:
    global _COMMENT_SYNC_SEQ
    with _COMMENT_SYNC_LOCKS_GUARD:
        _COMMENT_SYNC_SEQ += 1
        return _COMMENT_SYNC_SEQ
def _record_comment_sync_seq(repo: str, pr_number: int, head_sha: str, lane: str, seq: int) -> int | None:
    key = (repo, pr_number, head_sha.lower(), lane)
    with _COMMENT_SYNC_LOCKS_GUARD:
        prev = _COMMENT_SYNC_LATEST.get(key)
        if prev is None or seq > prev:
            _COMMENT_SYNC_LATEST[key] = seq; _COMMENT_SYNC_LATEST.move_to_end(key)  # noqa: E702
            while len(_COMMENT_SYNC_LATEST) > 4096: _COMMENT_SYNC_LATEST.popitem(last=False)  # noqa: E701
        return prev
def _next_comment_sync_seq(repo: str, pr_number: int, head_sha: str, lane: str) -> int:
    seq = _alloc_comment_sync_seq(); _record_comment_sync_seq(repo, pr_number, head_sha, lane, seq); return seq  # noqa: E702
def _is_superseded_comment_sync(repo: str, pr_number: int, head_sha: str, lane: str, sync_seq: int) -> bool:
    with _COMMENT_SYNC_LOCKS_GUARD: return _COMMENT_SYNC_LATEST.get((repo, pr_number, head_sha.lower(), lane), 0) > sync_seq  # noqa: E701
def _schedule_pr_comment_sync(sync_fn: Callable[[AuditVerdictPayload, Mapping[str, Any], int], bool], verdict: AuditVerdictPayload, payload: Mapping[str, Any], *, pub_seq: int | None = None) -> bool:
    slots = _resolve_sync_slots()
    if not slots.acquire(blocking=False):
        _LOGGER.warning("Blocked findings PR comment mirror skipped for %s#%d lane=%s verdict=%s (sync_pool_saturated)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict)
        return False
    seq, key = (pub_seq if pub_seq is not None else _alloc_comment_sync_seq()), (verdict.repo, verdict.pr_number, verdict.head_sha.lower(), verdict.lane)
    prev_seq = _record_comment_sync_seq(*key, seq)
    def _run() -> None:
        try: sync_fn(verdict, payload, seq)  # noqa: E701
        finally: slots.release()  # noqa: E701
    try: threading.Thread(target=_run, name=f"cm-pr-comment-{verdict.pr_number}-{verdict.lane}", daemon=True).start(); return True  # noqa: E701,E702
    except Exception:
        with _COMMENT_SYNC_LOCKS_GUARD:
            if _COMMENT_SYNC_LATEST.get(key) == seq:
                if prev_seq is None: _COMMENT_SYNC_LATEST.pop(key, None)  # noqa: E701
                else: _COMMENT_SYNC_LATEST[key] = prev_seq  # noqa: E701
        slots.release(); return False  # noqa: E702

@contextmanager
def _keyed_lock(table: dict[Any, list[Any]], key: Any) -> Iterator[None]:
    with _COMMENT_SYNC_LOCKS_GUARD:
        entry = table.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]: yield  # noqa: E701
    finally:
        with _COMMENT_SYNC_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] <= 0 and table.get(key) is entry: table.pop(key, None)  # noqa: E701

def _lane_comment_lock(repo: str, pr_number: int, lane: str) -> Any:
    return _keyed_lock(_COMMENT_SYNC_LOCKS, (repo, pr_number, lane))
def _can_publish_verdict(reconciler: Reconciler, repo: str | None = None) -> bool:
    c = reconciler.client
    app_slug = (getattr(c.token_provider.config, "app_slug", None) or "").strip().lower()
    if c.profile.name == "shadow" or not (getattr(c, "_allow_checks_write", False) and "publish_audit_check_run" in c.profile.allowed_mutations) or app_slug not in reconciler.trusted_audit_app_slugs: return False  # noqa: E701
    return True if repo is None else (reconciler.repo_publish_mode(repo) == "active" and reconciler._effective_publish_context(repo, reconciler.publish_context_for_repo(repo), reconciler.get_repo_policy(repo)) == "code-mower/gate")
def blocked_findings_comment_marker(lane: str) -> str:
    if not isinstance(lane, str) or _BLOCKED_FINDINGS_LANE_RE.fullmatch(lane) is None:
        raise ValueError(f"invalid blocked findings comment lane: {lane!r}")
    return f"<!-- {BLOCKED_FINDINGS_MARKER_PREFIX}:{lane} -->"
def _neutralize_mentions(text: str) -> str:
    return _MENTION_OR_CODE_RE.sub(lambda m: m.group(0) if m.group(0).startswith("`") else "&#64;", text)


def _sort_findings_table_rows(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    block: list[tuple[int, str]] = []
    for line in lines:
        if (match := _FINDING_ROW_SEV_RE.match(line)) is not None:
            block.append((_FINDING_SEV_RANK[match.group(1)], line))
            continue
        if block:
            block.sort(key=lambda pair: pair[0])
            out.extend(row for _, row in block)
            block.clear()
        out.append(line)
    if block:
        block.sort(key=lambda pair: pair[0])
        out.extend(row for _, row in block)
    return "\n".join(out)


def render_blocked_findings_pr_comment(verdict: AuditVerdictPayload, *, findings_text: str | None = None) -> str | None:
    marker, short_sha, full_sha = blocked_findings_comment_marker(verdict.lane), verdict.head_sha[:7], verdict.head_sha
    if verdict.verdict == "pass":
        return f"### Code Mower `{verdict.lane}` audit — RESOLVED (`{short_sha}`)\n\nAll blocking findings resolved on {full_sha}.\n\n{marker}"
    raw_text = findings_text if findings_text is not None else (verdict.to_check_run_payload().get("output") or {}).get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    safe_table = _sort_findings_table_rows(_neutralize_mentions(raw_text.strip().replace("<!--", "&lt;!--").replace("-->", "--&gt;")))
    if any(_FORBIDDEN_COMMENT_DIRECTIVE_RE.match(line) for line in safe_table.splitlines()):
        return None
    header = f"### Code Mower `{verdict.lane}` audit — BLOCKED (`{short_sha}`)"
    footer = f"Exact head SHA: {full_sha}\n\n{marker}"
    body = f"{header}\n\n{safe_table}\n\n{footer}"
    if len(body) <= MAX_BLOCKED_FINDINGS_COMMENT_CHARS:
        return body
    budget = MAX_BLOCKED_FINDINGS_COMMENT_CHARS - len(header) - len(footer) - len(_TRUNCATION_NOTE) - 4
    if budget <= 0:
        return None
    kept: list[str] = []
    used = 0
    for line in safe_table.splitlines():
        add = len(line) + (1 if kept else 0)
        if used + add > budget:
            break
        kept.append(line)
        used += add
    truncated = "\n".join(kept).rstrip() if kept else safe_table[:budget].rstrip()
    return f"{header}\n\n{truncated}{_TRUNCATION_NOTE}\n\n{footer}"

def _resolve_app_bot_login(client: Any) -> str:
    if raw := str(getattr(client, "status_creator_login", None) or "").strip().lower():
        return raw
    slug = str(getattr(getattr(getattr(client, "token_provider", None), "config", None), "app_slug", None) or "").strip().lower()
    return (slug if slug.endswith("[bot]") else f"{slug}[bot]") if slug else ""

def _find_bot_blocked_findings_comment(comments: Sequence[Any], *, app_bot_login: str, marker: str) -> tuple[int, str] | None:
    if not app_bot_login or not isinstance(comments, Sequence):
        return None
    matched: tuple[int, int, str] | None = None
    for idx, item in enumerate(comments):
        if not isinstance(item, Mapping) or type(cid := item.get("id")) is not int or cid <= 0 or not isinstance(user := item.get("user"), Mapping):
            continue
        login, user_type = str(user.get("login") or "").strip().lower(), str(user.get("type") or "").strip().lower()
        body = item.get("body")
        if login != app_bot_login or (user_type and user_type != "bot") or not isinstance(body, str) or body.count("<!--") != 1 or body.count("-->") != 1 or _HTML_COMMENT_RE.findall(body) != [marker]:
            continue
        cand = (cid, idx, body)
        if matched is None or (cand[0], cand[1]) > (matched[0], matched[1]):
            matched = cand
    return (matched[0], matched[2]) if matched is not None else None

def _is_current_pr_head(reconciler: Reconciler, verdict: AuditVerdictPayload) -> bool:
    client = reconciler.client
    if not callable(get_pr := getattr(client, "get_pull_request", None)):
        return False
    pr = get_pr(verdict.repo, verdict.pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False) if isinstance(client, GitHubAppClient) else get_pr(verdict.repo, verdict.pr_number)
    return isinstance(pr, Mapping) and isinstance(head := pr.get("head"), Mapping) and bool(_SHA40_RE.fullmatch(live_sha := str(head.get("sha") or "").strip().lower())) and live_sha == verdict.head_sha.lower()

def _include_structured_findings_enabled(reconciler: Reconciler, repo: str, explicit: bool | None, *, defer_refresh: bool = False, allow_refresh: bool = True, pr_number: int | None = None) -> bool:
    if (explicit is not None and explicit is not True) or (isinstance(reconciler, Reconciler) and (not _can_publish_verdict(reconciler) or reconciler.repo_publish_mode(repo) != "active")): return False  # noqa: E701
    slug, lock, policies = repo.strip().lower(), getattr(reconciler, "_policy_lock", None), getattr(reconciler, "_repo_policies", None)
    pinned, cached_at, is_expired = getattr(reconciler, "_pinned_policy_repos", None), getattr(reconciler, "_policy_cached_at", None), getattr(reconciler, "_is_auto_read_expired", None)
    branches, branch_tag = getattr(reconciler, "_policy_branches", None), getattr(reconciler, "_branch_tag", None)
    if lock is not None and isinstance(policies, Mapping) and isinstance(pinned, (set, frozenset)) and isinstance(cached_at, Mapping) and callable(is_expired):
        known_meta, privacy_ok = getattr(getattr(reconciler, "client", None), "_known_repo_meta", None), getattr(reconciler, "_auto_read_privacy_ok", None)
        cur_branch, repo_private = known_meta(slug) if callable(known_meta) else (None, None)
        if slug not in policies and callable(get_pol := getattr(reconciler, "get_repo_policy", None)): get_pol(repo)  # noqa: E701
        def _valid_locked() -> tuple[Any | None, bool]:
            pol = policies.get(slug)
            if pol is None: return None, True  # noqa: E701
            if getattr(pol, "policy_error", None) is not None: return None, False  # noqa: E701
            if slug in pinned: return pol, False  # noqa: E701
            if callable(privacy_ok) and not privacy_ok(repo_private): return None, (repo_private is None)  # noqa: E701
            if is_expired(cached_at.get(slug)) or (isinstance(branches, Mapping) and callable(branch_tag) and (not cur_branch or branches.get(slug) != branch_tag(cur_branch))):
                return None, True
            return pol, False
        with lock:
            repo_policy, needs_refresh = _valid_locked()
        if allow_refresh and needs_refresh and callable(resolve_pol := getattr(reconciler, "_resolve_repo_policy", None)) and callable(auto_en := getattr(reconciler, "_is_policy_auto_read_enabled", None)) and getattr(getattr(reconciler, "client", None), "allow_single_file_config_read", False) and auto_en():
            if defer_refresh: return True  # noqa: E701
            if pr_number is None or not callable(get_pr := getattr(client := getattr(reconciler, "client", None), "get_pull_request", None)): return False  # noqa: E701
            try: pr = get_pr(repo, pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False) if isinstance(client, GitHubAppClient) else get_pr(repo, pr_number)  # noqa: E701
            except Exception: return False  # noqa: E701
            base_repo = pr.get("base", {}).get("repo") if isinstance(pr, Mapping) and isinstance(pr.get("base"), Mapping) else None
            live_branch = base_repo.get("default_branch").strip() if isinstance(base_repo, Mapping) and isinstance(base_repo.get("default_branch"), str) else ""
            live_private = base_repo.get("private") if isinstance(base_repo, Mapping) and type(base_repo.get("private")) is bool else None
            if not live_branch or live_private is None or (callable(privacy_ok) and not privacy_ok(live_private)): return False  # noqa: E701
            cur_branch, repo_private = live_branch, live_private
            try: refreshed = resolve_pol(slug, live_branch, repo_private=live_private, halt_on_unauthorized=False, allow_retry=False) if isinstance(reconciler, Reconciler) else resolve_pol(slug, live_branch, repo_private=live_private)  # noqa: E701
            except Exception: return False  # noqa: E701
            if refreshed is None or getattr(refreshed, "policy_error", None) is not None: return False  # noqa: E701
            with lock:
                repo_policy, _ = _valid_locked()
        if repo_policy is None: return False  # noqa: E701
    else:
        repo_policy = get_pol(repo) if callable(get_pol := getattr(reconciler, "get_repo_policy", None)) else None
        if repo_policy is None or getattr(repo_policy, "policy_error", None) is not None: return False  # noqa: E701
    if isinstance(reconciler, Reconciler) and not _can_publish_verdict(reconciler, repo): return False  # noqa: E701
    if lock is not None and isinstance(policies, Mapping) and isinstance(pinned, (set, frozenset)) and isinstance(cached_at, Mapping) and callable(is_expired):
        with lock:
            repo_policy, _ = _valid_locked()
        if repo_policy is None or (isinstance(reconciler, Reconciler) and reconciler._effective_publish_context(repo, reconciler.publish_context_for_repo(repo), repo_policy) != "code-mower/gate"): return False  # noqa: E701
    if type(direct := getattr(repo_policy, "include_structured_findings", None)) is bool: return direct  # noqa: E701
    return (getattr(pub, "include_structured_findings", None) if (pub := getattr(repo_policy, "publication", None)) is not None else None) is True

def sync_blocked_findings_pr_comment(reconciler: Reconciler, verdict: AuditVerdictPayload, *, check_run_payload: Mapping[str, Any] | None = None, include_structured_findings: bool | None = None, sync_seq: int | None = None) -> bool:
    """Fail-open rolling PR comment mirror for sanitized blocked audit findings."""
    try:
        seq = sync_seq if sync_seq is not None else _alloc_comment_sync_seq()
        if _is_superseded_comment_sync(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, seq): return False  # noqa: E701
        if not _include_structured_findings_enabled(reconciler, verdict.repo, include_structured_findings, pr_number=verdict.pr_number): return False  # noqa: E701
        payload = check_run_payload if check_run_payload is not None else verdict.to_check_run_payload()
        out = payload.get("output") if isinstance(payload, Mapping) else None
        findings_text = out.get("text") if isinstance(out, Mapping) else None
        if verdict.verdict == "blocked" and not (isinstance(findings_text, str) and findings_text.strip()): return False  # noqa: E701
        marker, body = blocked_findings_comment_marker(verdict.lane), render_blocked_findings_pr_comment(verdict, findings_text=findings_text)
        if body is None: return False  # noqa: E701
        client, app_bot_login, list_fn = reconciler.client, _resolve_app_bot_login(reconciler.client), getattr(reconciler.client, "list_issue_comments", None)
        if not app_bot_login or not callable(list_fn):
            _LOGGER.warning("Blocked findings PR comment mirror skipped for %s#%d lane=%s verdict=%s (missing_comment_client)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict)
            return False
        is_gh = isinstance(client, GitHubAppClient)
        if sync_seq is None: _record_comment_sync_seq(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, seq)  # noqa: E701
        with _lane_comment_lock(verdict.repo, verdict.pr_number, verdict.lane):
            if _is_superseded_comment_sync(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, seq) or not _include_structured_findings_enabled(reconciler, verdict.repo, include_structured_findings, pr_number=verdict.pr_number): return False  # noqa: E701
            comments = list_fn(verdict.repo, verdict.pr_number, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False) if is_gh else list_fn(verdict.repo, verdict.pr_number)
            existing = _find_bot_blocked_findings_comment(comments, app_bot_login=app_bot_login, marker=marker)
            def _can_write() -> bool:
                return (
                    _include_structured_findings_enabled(reconciler, verdict.repo, include_structured_findings, pr_number=verdict.pr_number)
                    and _is_current_pr_head(reconciler, verdict)
                    and not _is_superseded_comment_sync(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, seq)
                    and _include_structured_findings_enabled(reconciler, verdict.repo, include_structured_findings, allow_refresh=False)
                )
            if (verdict.verdict == "pass" and existing is None) or not _can_write(): return False  # noqa: E701
            if existing is not None:
                comment_id, existing_body = existing
                if existing_body == body: return True  # noqa: E701
                if not callable(update_fn := getattr(client, "update_managed_issue_comment", None)):
                    _LOGGER.warning("Blocked findings PR comment mirror skipped for %s#%d lane=%s verdict=%s (missing_update_callback)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict)
                    return False
                update_fn(verdict.repo, comment_id, body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False, before_patch=_can_write) if is_gh else update_fn(verdict.repo, comment_id, body)
                return True
            if not callable(post_fn := getattr(client, "post_managed_issue_comment", None)):
                _LOGGER.warning("Blocked findings PR comment mirror skipped for %s#%d lane=%s verdict=%s (missing_post_callback)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict)
                return False
            post_fn(verdict.repo, verdict.pr_number, body, halt_on_forbidden=False, halt_on_unauthorized=False, allow_retry=False) if is_gh else post_fn(verdict.repo, verdict.pr_number, body)
            return True
    except Exception as exc:
        status_part = f" status={exc.status}" if isinstance(exc, GitHubAPIError) else ""
        _LOGGER.warning("Blocked findings PR comment mirror failed for %s#%d lane=%s verdict=%s (%s%s)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict, type(exc).__name__, status_part)
        return False

def _flush_deferred_pr_comments(deferred: Sequence[tuple[Reconciler, AuditVerdictPayload, Mapping[str, Any], bool | None, int]]) -> bool:
    return any([
        _include_structured_findings_enabled(d_rec, d_v.repo, d_inc, defer_refresh=True)
        and _schedule_pr_comment_sync(lambda v, pl, seq, _r=d_rec, _i=d_inc: sync_blocked_findings_pr_comment(_r, v, check_run_payload=pl, include_structured_findings=_i, sync_seq=seq), d_v, d_pl, pub_seq=d_seq)
        for d_rec, d_v, d_pl, d_inc, d_seq in deferred
    ])
