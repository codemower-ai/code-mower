"""Worker pool HTTP endpoints and state-store wiring."""
from __future__ import annotations

import hmac, hashlib, logging, math, re, sqlite3, threading  # noqa: E401
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from .. import audit_publication as publication
from ..context_store import strict_json
from . import audit_dispatch, cloud_telemetry, policy_parity
from .audit_dispatch import AuditDispatchError, AuditDispatchKey, AuditVerdictPayload, IdempotentAuditDispatchLedger
from .auth import GitHubAppAuthError, GitHubAppRateLimitError, MutationsHaltedError, RepositoryNotAllowedError
from .client import GitHubAPIError, GitHubAppClient
from .dispatcher import DispatchReceipt, IdempotentAuditDispatcher, ReconciliationTask, TaskDispatchError
from .reconciler import Reconciler
from .state_store import GateStateStore, GateStateStoreError, GateStateStoreValidationError, WorkerDrainConflictError
from .webhook import verify_webhook_signature

_LOGGER = logging.getLogger(__name__)
BLOCKED_FINDINGS_MARKER_PREFIX = "CODE_MOWER_BLOCKED_FINDINGS"
MAX_BLOCKED_FINDINGS_COMMENT_CHARS = 16_384
_BLOCKED_FINDINGS_LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_FORBIDDEN_COMMENT_DIRECTIVE_RE = re.compile(r"(?i)^\s*CODE_MOWER_(?:DECISION|AUDIT_VERDICT|BUILDER)\b")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_MENTION_OR_CODE_RE = re.compile(r"`[^`\n|]+`|(?<![A-Za-z0-9_])@(?=[A-Za-z0-9])")
_TRUNCATION_NOTE = "\n\n*(Findings table truncated for PR comment length; see Check Run for full output.)*"
_COMMENT_SYNC_LOCKS_GUARD = threading.Lock()
_COMMENT_SYNC_LOCKS: dict[tuple[str, int, str], list[Any]] = {}
_VERDICT_PUBLISH_LOCKS: dict[tuple[str, int, str, str], list[Any]] = {}
_COMMENT_SYNC_LATEST: OrderedDict[tuple[str, int, str, str], int] = OrderedDict()
_COMMENT_SYNC_SEQ = 0
_COMMENT_SYNC_SLOTS = threading.Semaphore(8)
_DEFER_PR_COMMENT_SYNC = threading.local()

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
    if not _COMMENT_SYNC_SLOTS.acquire(blocking=False):
        _LOGGER.warning("Blocked findings PR comment mirror skipped for %s#%d lane=%s verdict=%s (sync_pool_saturated)", verdict.repo, verdict.pr_number, verdict.lane, verdict.verdict)
        return False
    seq, key = (pub_seq if pub_seq is not None else _alloc_comment_sync_seq()), (verdict.repo, verdict.pr_number, verdict.head_sha.lower(), verdict.lane)
    prev_seq = _record_comment_sync_seq(*key, seq)
    def _run() -> None:
        try: sync_fn(verdict, payload, seq)  # noqa: E701
        finally: _COMMENT_SYNC_SLOTS.release()  # noqa: E701
    try: threading.Thread(target=_run, name=f"cm-pr-comment-{verdict.pr_number}-{verdict.lane}", daemon=True).start(); return True  # noqa: E701,E702
    except Exception:
        with _COMMENT_SYNC_LOCKS_GUARD:
            if _COMMENT_SYNC_LATEST.get(key) == seq:
                if prev_seq is None: _COMMENT_SYNC_LATEST.pop(key, None)  # noqa: E701
                else: _COMMENT_SYNC_LATEST[key] = prev_seq  # noqa: E701
        _COMMENT_SYNC_SLOTS.release(); return False  # noqa: E702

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

def _verdict_publish_lock(repo: str, pr_number: int, head_sha: str, lane: str) -> Any:
    return _keyed_lock(_VERDICT_PUBLISH_LOCKS, (repo, pr_number, head_sha.lower(), lane))

WORKER_STATUS_SCHEMA, MAX_WORKER_REQUEST_BYTES = "code_mower.workerStatus.v1", 65_536
MAX_CLAIM_WAIT_SECONDS, DEFAULT_INFRA_ERROR_CODE = 25.0, "worker_infra_error"
WORKER_POST_LIMITS: Mapping[str, int] = {
    "/worker/claim": MAX_WORKER_REQUEST_BYTES,
    "/worker/heartbeat": MAX_WORKER_REQUEST_BYTES,
    "/worker/drain": MAX_WORKER_REQUEST_BYTES,
    "/worker/resume": MAX_WORKER_REQUEST_BYTES,
}
WORKER_CONTROL_PATHS: frozenset[str] = frozenset({"/worker/drain", "/worker/resume"})
_CLAIM_KEYS, _HEARTBEAT_KEYS = frozenset({"worker_id", "version", "lanes", "host", "active_jobs", "wait_seconds", "lane_health"}), frozenset({"lease_token", "worker_id", "version", "lanes", "host", "active_jobs", "lane_health"})
_DRAIN_KEYS, _RESUME_KEYS = frozenset({"worker_id", "reason", "requested_by", "if_not_draining"}), frozenset({"worker_id", "expected_reason", "expected_requested_by", "expected_drain_token"})
_KEY_FIELDS = ("repo", "pr_number", "head_sha", "lane")
_INFRA_ERR_KEYS, _STORE_ERRORS = frozenset({"lease_token", "worker_id", "infra_error", "error_code", *_KEY_FIELDS}), (GateStateStoreError, sqlite3.Error)
_STORE_503 = (503, {"error": "state_store_unavailable", "retryable": True})
_UNSET = object()
def _emit_reviewer_telemetry_safe(telemetry_emitter: Any, *, verdict: AuditVerdictPayload | None = None, job: Mapping[str, Any] | None = None, infra_error: bool = False, error_code: str | None = None, attempt: int | None = None, lease_token: str | None = None) -> None:
    try:
        emitter = cloud_telemetry.get_default_emitter() if telemetry_emitter is _UNSET else telemetry_emitter
        if emitter is None: return  # noqa: E701
        job_id = (str(job.get("dispatch_id") or "") if isinstance(job, Mapping) else "") or None
        if attempt is None and isinstance(job, Mapping) and type(job.get("infra_retries")) is int: attempt = int(job["infra_retries"])  # noqa: E701
        run_id = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()[:16] if lease_token else None
        if infra_error and isinstance(job, Mapping):
            emitter.emit_infra_error(repo=str(job.get("repo") or ""), pr_number=job.get("pr_number"), head_sha=str(job.get("head_sha") or ""), lane=str(job.get("lane") or ""), error_code=str(error_code or DEFAULT_INFRA_ERROR_CODE), job_id=job_id, attempt=attempt, run_id=run_id)
        elif verdict is not None:
            emitter.emit_verdict(verdict, job_id=job_id, attempt=attempt, run_id=run_id)
    except Exception: pass  # noqa: E701
class _ShadowModeBlockedError(RuntimeError): ...
class _PrePublishLookupError(RuntimeError): ...
class _StateStoreDispatchLedger(IdempotentAuditDispatchLedger):
    def __init__(self, state_store: GateStateStore) -> None: super().__init__(); self._store = state_store  # noqa: E701,E702
    def has_dispatched(self, key: AuditDispatchKey) -> bool: return self._store.has_dispatched(key)  # noqa: E701
    def try_claim(self, key: AuditDispatchKey, *, force_retry: bool = False) -> bool: return True if force_retry else not self._store.has_dispatched(key)  # noqa: E701
    def release(self, key: AuditDispatchKey) -> None: return None  # noqa: E701
def verify_bearer_token(auth_headers: Sequence[str], expected_token: str) -> bool:
    return bool(expected_token) and len(auth_headers) == 1 and (raw := str(auth_headers[0]).strip()).startswith("Bearer ") and bool(tok := raw[7:]) and not any(ch.isspace() for ch in tok) and hmac.compare_digest(tok.encode("utf-8"), expected_token.encode("utf-8"))
def verify_hmac_headers(sig_headers: Sequence[str], raw_body: bytes, secret: str) -> bool: return bool(secret) and len(sig_headers) == 1 and verify_webhook_signature(raw_body, sig_headers[0], secret)  # noqa: E701
def _parse_json(raw_body: bytes, allowed: frozenset[str] | None = None) -> dict[str, Any]:
    pl = strict_json(raw_body.decode("utf-8"))
    if allowed is not None and not set(pl).issubset(allowed): raise ValueError("unexpected fields")  # noqa: E701
    return pl
def _parse_optional_json(raw_body: bytes, allowed: frozenset[str]) -> dict[str, Any]:
    return {} if not raw_body else _parse_json(raw_body, allowed)
def _lease_409(res: Mapping[str, Any]) -> tuple[int, dict[str, Any]]: return 409, {"ok": False, "status": res["status"], "reason": res["reason"]}  # noqa: E701
def _can_publish_verdict(reconciler: Reconciler, repo: str | None = None) -> bool:
    c = reconciler.client
    app_slug = (getattr(c.token_provider.config, "app_slug", None) or "").strip().lower()
    if c.profile.name == "shadow" or not (getattr(c, "_allow_checks_write", False) and "publish_audit_check_run" in c.profile.allowed_mutations) or app_slug not in reconciler.trusted_audit_app_slugs: return False  # noqa: E701
    return True if repo is None else (reconciler.repo_publish_mode(repo) == "active" and reconciler._effective_publish_context(repo, reconciler.publish_context_for_repo(repo), reconciler.get_repo_policy(repo)) == "code-mower/gate")
def build_readyz_worker_pool(state_store: GateStateStore) -> dict[str, Any]:
    online = [w for w in state_store.list_workers() if not w.get("stale")]
    return {"online_workers": len(online), "versions": sorted({str(w["version"]) for w in online if w.get("version")}), "queue": state_store.queue_summary()}
class _StateStoreAuditDispatcher(IdempotentAuditDispatcher):
    def __init__(self, state_store: GateStateStore, reconciler: Reconciler | None = None, trusted_lanes: Sequence[str] | None = None) -> None:
        self._store, self._reconciler, self._trusted_lanes = state_store, reconciler, (frozenset(audit_dispatch._lanes(trusted_lanes)) if trusted_lanes is not None else None)
        super().__init__(lambda t: DispatchReceipt(True, "queued", t.task_id), ledger=_StateStoreDispatchLedger(state_store))
    def dispatch(self, task: ReconciliationTask, *, force_retry: bool = False) -> DispatchReceipt:
        if not isinstance(task, ReconciliationTask) or type(force_retry) is not bool: raise TaskDispatchError("invalid audit task or force_retry")  # noqa: E701
        if self._reconciler is not None and not _can_publish_verdict(self._reconciler, task.repo): return DispatchReceipt(False, "deduped", task.task_id)  # noqa: E701
        try: key = AuditDispatchKey(task.repo, task.pr_number, task.head_sha, task.lane)  # noqa: E701
        except AuditDispatchError as exc: raise TaskDispatchError(str(exc)) from exc  # noqa: E701
        if self._trusted_lanes is not None and key.lane not in self._trusted_lanes: return DispatchReceipt(False, "deduped", task.task_id)  # noqa: E701
        enqueued, job = self._store.enqueue_job(key, force_retry=force_retry)
        return DispatchReceipt(True, "queued" if enqueued else "deduped", task.task_id, result=job)
def build_state_store_audit_dispatcher(state_store: GateStateStore, reconciler: Reconciler | None = None, trusted_lanes: Sequence[str] | None = None) -> IdempotentAuditDispatcher: return _StateStoreAuditDispatcher(state_store, reconciler, trusted_lanes)  # noqa: E701
def _check_run_matches(run: Any, payload: Mapping[str, Any], app_slug: str) -> bool:
    out = payload.get("output") or {}
    return isinstance(run, Mapping) and isinstance(app := run.get("app"), Mapping) and str(app.get("slug") or "").strip().lower() == app_slug and run.get("name") == payload["name"] and run.get("status") == payload["status"] and run.get("conclusion") == payload["conclusion"] and (run.get("details_url") or "") == (payload.get("details_url") or "") and isinstance(ro := run.get("output"), Mapping) and ro.get("title") == out.get("title") and ro.get("summary") == out.get("summary") and (ro.get("text") or "") == (out.get("text") or "")

def _has_matching_check_run(client: Any, repo: str, payload: Mapping[str, Any], app_slug: str) -> bool:
    runs = client.list_check_runs(repo, payload["head_sha"], check_name=payload["name"], filter_mode="all") if isinstance(client, GitHubAppClient) else client.list_check_runs(repo, payload["head_sha"])
    return any(_check_run_matches(r, payload, app_slug) for r in runs)

def _check_run_publication_state(client: Any, repo: str, pr_number: int, payload: Mapping[str, Any], app_slug: str) -> tuple[bool, bool]:
    runs = list(client.list_check_runs(repo, payload["head_sha"], check_name=payload["name"], filter_mode="all") if isinstance(client, GitHubAppClient) else client.list_check_runs(repo, payload["head_sha"]))
    pr_prefix = f"PR #{pr_number} "
    pr_runs = [(idx, r) for idx, r in enumerate(runs) if isinstance(r, Mapping) and isinstance(app := r.get("app"), Mapping) and str(app.get("slug") or "").strip().lower() == app_slug and r.get("name") == payload["name"] and isinstance(ro := r.get("output"), Mapping) and str(ro.get("title") or "").startswith(pr_prefix)]
    if not any(_check_run_matches(r, payload, app_slug) for _, r in pr_runs): return False, True  # noqa: E701
    latest = max(pr_runs, key=lambda pair: (str(pair[1].get("completed_at") or pair[1].get("started_at") or ""), pair[1].get("id") if type(pair[1].get("id")) is int else 0, pair[0]))[1]
    return True, _check_run_matches(latest, payload, app_slug)
def blocked_findings_comment_marker(lane: str) -> str:
    if not isinstance(lane, str) or _BLOCKED_FINDINGS_LANE_RE.fullmatch(lane) is None:
        raise ValueError(f"invalid blocked findings comment lane: {lane!r}")
    return f"<!-- {BLOCKED_FINDINGS_MARKER_PREFIX}:{lane} -->"

def _neutralize_mentions(text: str) -> str:
    return _MENTION_OR_CODE_RE.sub(lambda m: m.group(0) if m.group(0).startswith("`") else "&#64;", text)

def render_blocked_findings_pr_comment(verdict: AuditVerdictPayload, *, findings_text: str | None = None) -> str | None:
    marker, short_sha, full_sha = blocked_findings_comment_marker(verdict.lane), verdict.head_sha[:7], verdict.head_sha
    if verdict.verdict == "pass":
        return f"### Code Mower `{verdict.lane}` audit — RESOLVED (`{short_sha}`)\n\nAll blocking findings resolved on {full_sha}.\n\n{marker}"
    raw_text = findings_text if findings_text is not None else (verdict.to_check_run_payload().get("output") or {}).get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    safe_table = _neutralize_mentions(raw_text.strip().replace("<!--", "&lt;!--").replace("-->", "--&gt;"))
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

def make_verdict_callback(reconciler: Reconciler, *, include_structured_findings: bool | None = None) -> Callable[[AuditVerdictPayload], dict[str, Any]]:
    def _assert_publish_allowed(repo: str) -> None:
        if not _can_publish_verdict(reconciler, repo):
            if reconciler.client.profile.name == "shadow" or reconciler.repo_publish_mode(repo) != "active" or reconciler._effective_publish_context(repo, reconciler.publish_context_for_repo(repo), reconciler.get_repo_policy(repo)) != "code-mower/gate": raise _ShadowModeBlockedError("shadow_mode_blocked")  # noqa: E701
            raise RuntimeError("audit check-run publication requires active_pr_ops with allow_checks_write and trusted app_slug")
    def _on_verdict(verdict: AuditVerdictPayload) -> dict[str, Any]:
        _assert_publish_allowed(verdict.repo)
        payload, app_slug = verdict.to_check_run_payload(), (getattr(reconciler.client.token_provider.config, "app_slug", None) or "").strip().lower()
        with _verdict_publish_lock(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane):
            _assert_publish_allowed(verdict.repo)
            try: exists, should_sync = _check_run_publication_state(reconciler.client, verdict.repo, verdict.pr_number, payload, app_slug)  # noqa: E701
            except Exception as exc: raise _PrePublishLookupError(str(exc)) from exc  # noqa: E701
            if not exists:
                _assert_publish_allowed(verdict.repo)
                reconciler.client.create_audit_check_run(verdict.repo, **payload)
                pub_seq = _next_comment_sync_seq(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane) if should_sync else None
            else:
                pub_seq = _alloc_comment_sync_seq() if should_sync else None
        reconciler.invalidate_poll_freshness(verdict.repo, verdict.pr_number)
        try: reconciler.dispatcher.dispatch(ReconciliationTask.create(repo=verdict.repo, pr_number=verdict.pr_number, head_sha=verdict.head_sha, source="webhook", lane=verdict.lane, action="audit_verdict"))  # noqa: E701
        except Exception: pass  # noqa: E701
        if not should_sync or pub_seq is None:
            return {"pr_comment_synced": False}
        if isinstance(pending := getattr(_DEFER_PR_COMMENT_SYNC, "pending", None), list):
            pending.append((reconciler, verdict, payload, include_structured_findings, pub_seq))
            return {"pr_comment_synced": False}
        if exists: _record_comment_sync_seq(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane, pub_seq)  # noqa: E701
        return {"pr_comment_synced": sync_blocked_findings_pr_comment(reconciler, verdict, check_run_payload=payload, include_structured_findings=include_structured_findings, sync_seq=pub_seq)}
    return _on_verdict
def wire_state_store(reconciler: Reconciler, state_store: GateStateStore, on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None, *, enable_dispatch: bool = True, trusted_lanes: Sequence[str] | None = None) -> Callable[[AuditVerdictPayload], Any]:
    if reconciler.state_store is None: reconciler.attach_state_store(state_store)  # noqa: E701
    for slug, entry in state_store.list_repo_policies().items():
        if reconciler.client.allowlist.contains(slug) and (parsed := policy_parity.parse_repo_policy_projection(entry["policy"])).policy_error is None: reconciler.set_repo_policy(slug, parsed)  # noqa: E701
    if enable_dispatch and reconciler.audit_dispatcher is None and (on_audit_verdict is not None or _can_publish_verdict(reconciler)): reconciler.set_audit_dispatcher(build_state_store_audit_dispatcher(state_store, reconciler, trusted_lanes))  # noqa: E701
    return make_verdict_callback(reconciler) if on_audit_verdict is None else on_audit_verdict
def handle_worker_status(auth_headers: Sequence[str], *, state_store: GateStateStore, worker_token: str) -> tuple[int, dict[str, Any], dict[str, str] | None]:
    if not verify_bearer_token(auth_headers, worker_token): return 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}  # noqa: E701
    try: return 200, {"schema": WORKER_STATUS_SCHEMA, **state_store.worker_status_snapshot()}, None  # noqa: E701
    except _STORE_ERRORS: return *_STORE_503, None  # noqa: E701
def _drain_conflict_409(exc: WorkerDrainConflictError) -> tuple[int, dict[str, Any], None]:
    raw_msg = str(exc).strip()
    msg = raw_msg if raw_msg and len(raw_msg) <= 256 and not publication.contains_unsafe_finding_text(raw_msg) else "worker drain conflict"
    raw_workers = getattr(exc, "draining_workers", ())
    if not isinstance(raw_workers, Sequence) or isinstance(raw_workers, (str, bytes)):
        return *_STORE_503, None
    workers: list[dict[str, Any]] = []
    for row in raw_workers:
        if not isinstance(row, Mapping):
            return *_STORE_503, None
        try:
            workers.append(GateStateStore._decode_drain_row(row))
        except GateStateStoreError:
            return *_STORE_503, None
    return 409, {"ok": False, "error": "drain_conflict", "message": msg, "draining_workers": workers}, None
def handle_worker_drain_control(path: str, auth_headers: Sequence[str], raw_body: bytes, *, state_store: GateStateStore, worker_token: str) -> tuple[int, dict[str, Any], dict[str, str] | None]:
    if path not in WORKER_CONTROL_PATHS:
        return 404, {"error": "not_found"}, None
    if not verify_bearer_token(auth_headers, worker_token):
        return 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}
    try:
        if path == "/worker/drain":
            pl = _parse_optional_json(raw_body, _DRAIN_KEYS)
            if_not_draining = pl.get("if_not_draining", False)
            if type(if_not_draining) is not bool:
                raise ValueError("invalid if_not_draining")
            res = state_store.set_worker_drain(pl.get("worker_id", "*"), draining=True, reason=pl.get("reason", ""), requested_by=pl.get("requested_by", "operator"), if_not_draining=if_not_draining)
            return 200, {"ok": True, **res}, None
        pl = _parse_optional_json(raw_body, _RESUME_KEYS)
        for key in ("expected_reason", "expected_requested_by", "expected_drain_token"):
            if key in pl and not isinstance(pl[key], str):
                raise ValueError(f"invalid {key}")
        if "expected_drain_token" in pl and not pl["expected_drain_token"]:
            raise ValueError("invalid expected_drain_token")
        res = state_store.set_worker_drain(pl.get("worker_id", "*"), draining=False, expected_reason=pl.get("expected_reason"), expected_requested_by=pl.get("expected_requested_by"), expected_drain_token=pl.get("expected_drain_token"))
        return 200, {"ok": True, "worker_id": res["worker_id"], "draining": res["draining"], "in_flight_jobs": res["in_flight_jobs"]}, None
    except WorkerDrainConflictError as exc:
        return _drain_conflict_409(exc)
    except (GateStateStoreValidationError, ValueError, TypeError, RecursionError):
        return 400, {"error": f"invalid_{path.strip('/').replace('/', '_').replace('-', '_')}"}, None
    except _STORE_ERRORS:
        return *_STORE_503, None
def _resolve_clone_token_minter(reconciler: Reconciler, mint_clone_token: Callable[[str], Mapping[str, Any] | Any] | None) -> Callable[[str], Mapping[str, Any] | Any] | None:
    if mint_clone_token is not None: return mint_clone_token  # noqa: E701
    provider = getattr(getattr(reconciler, "client", None), "token_provider", None)
    if getattr(getattr(provider, "config", None), "allow_worker_clone_tokens", False) is not True: return None  # noqa: E701
    minter = getattr(provider, "mint_worker_clone_token", None)
    return minter if callable(minter) else None
def _extract_clone_token_fields(result: Any) -> tuple[str, str]:
    tok = (result.get("token") if "token" in result else result.get("clone_token")) if isinstance(result, Mapping) else getattr(result, "token", None)
    exp = (result.get("expires_at") if "expires_at" in result else result.get("clone_token_expires_at")) if isinstance(result, Mapping) else getattr(result, "expires_at", None)
    tok_str = tok.strip() if isinstance(tok, str) else ""
    if not tok_str or any(ord(c) <= 32 or ord(c) >= 127 for c in tok_str): raise ValueError("invalid clone token")  # noqa: E701
    exp_str = exp.isoformat() if hasattr(exp, "isoformat") else (exp.strip() if isinstance(exp, str) else "")
    if not exp_str: raise ValueError("missing clone token expiry")  # noqa: E701
    return tok_str, exp_str
def _sanitize_clone_token_error(exc: Exception) -> str:
    if isinstance(exc, RepositoryNotAllowedError): return "repo_not_allowed"  # noqa: E701
    if isinstance(exc, MutationsHaltedError): return "installation_halted"  # noqa: E701
    if isinstance(exc, GitHubAppRateLimitError): return "rate_limited"  # noqa: E701
    if isinstance(exc, GitHubAppAuthError):
        msg = str(exc).lower()
        if "permission" in msg: return "clone_token_permission_denied"  # noqa: E701
        if "http 422" in msg or "repository scope" in msg: return "clone_token_scope_rejected"  # noqa: E701
        return "clone_token_auth_unavailable"
    return "clone_token_unavailable"
def dispatch_worker_post(path: str, sig_headers: Sequence[str], raw_body: bytes, *, state_store: GateStateStore, worker_token: str, reconciler: Reconciler, mint_clone_token: Callable[[str], Mapping[str, Any] | Any] | None = None) -> tuple[int, dict[str, Any]]:
    if not verify_hmac_headers(sig_headers, raw_body, worker_token): return 403, {"error": "invalid_signature"}  # noqa: E701
    try:
        if path == "/worker/claim":
            pl = _parse_json(raw_body, _CLAIM_KEYS)
            raw_wait, lane_health = pl.get("wait_seconds", 0.0), pl.get("lane_health")
            if not {"worker_id", "version", "lanes"}.issubset(pl) or isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(float(raw_wait)) or (lane_health is not None and not isinstance(lane_health, dict)): raise ValueError("invalid claim")  # noqa: E701
            state_store.record_worker_heartbeat(pl["worker_id"], version=pl["version"], lanes=pl["lanes"], host=pl.get("host", ""), active_jobs=pl.get("active_jobs", 0), lane_health=lane_health)
            if callable(emit_hb := getattr(reconciler, "emit_worker_heartbeats", None)):
                try: emit_hb(worker_id=pl["worker_id"], state_store=state_store)  # noqa: E701
                except Exception: pass  # noqa: E701
            claimed, draining, in_flight = state_store.wait_for_job_with_status(pl["worker_id"], pl["lanes"], timeout_seconds=min(MAX_CLAIM_WAIT_SECONDS, max(0.0, float(raw_wait))), allowed_repos=reconciler.client.allowlist.repositories)
            if draining:
                return 200, {"ok": True, "job": None, "draining": True, "in_flight_jobs": in_flight}
            if isinstance(claimed, Mapping):
                job_resp = dict(claimed)
                minter = _resolve_clone_token_minter(reconciler, mint_clone_token)
                if minter is not None and isinstance(job_resp.get("repo"), str):
                    try:
                        job_resp["clone_token"], job_resp["clone_token_expires_at"] = _extract_clone_token_fields(minter(job_resp["repo"]))
                    except Exception as exc:
                        job_resp["clone_token_error"] = _sanitize_clone_token_error(exc)
                claimed = job_resp
            return 200, {"ok": True, "job": claimed}
        if path == "/worker/heartbeat":
            pl = _parse_json(raw_body, _HEARTBEAT_KEYS)
            ver, lanes, host, active, lane_health = pl.get("version"), pl.get("lanes"), pl.get("host"), pl.get("active_jobs"), pl.get("lane_health")
            if not {"lease_token", "worker_id"}.issubset(pl) or (ver is not None and (not isinstance(ver, str) or not ver.strip() or len(ver.strip()) > 64)) or (lanes is not None and (ver is None or not isinstance(lanes, list) or not all(isinstance(x, str) for x in lanes))) or (host is not None and (not isinstance(host, str) or len(host) > 253)) or (active is not None and (type(active) is not int or active < 0)) or (lane_health is not None and not isinstance(lane_health, dict)): raise ValueError("invalid heartbeat")  # noqa: E701
            hb_res = state_store.heartbeat_job(pl["lease_token"], pl["worker_id"])
            if hb_res.get("ok") is True and not hb_res.get("cancelled"):
                if ver is not None and lanes is not None: state_store.record_worker_heartbeat(pl["worker_id"], version=ver, lanes=lanes, host=host or "", active_jobs=0 if active is None else active, lane_health=lane_health)  # noqa: E701
                else: state_store.touch_worker_heartbeat(pl["worker_id"], active_jobs=active, lane_health=lane_health)  # noqa: E701
                if callable(emit_hb := getattr(reconciler, "emit_worker_heartbeats", None)):
                    try: emit_hb(worker_id=pl["worker_id"], state_store=state_store)  # noqa: E701
                    except Exception: pass  # noqa: E701
            return 200, hb_res
    except RepositoryNotAllowedError: return 403, {"error": "repo_not_allowed"}  # noqa: E701
    except (GateStateStoreValidationError, ValueError, TypeError, RecursionError): return 400, {"error": f"invalid_{path.strip('/').replace('/', '_').replace('-', '_')}"}  # noqa: E701
    except _STORE_ERRORS: return _STORE_503  # noqa: E701
    return 404, {"error": "not_found"}
def _validate_verdict(reconciler: Reconciler, fields: Mapping[str, Any], trusted_lanes: Sequence[str], ledger: IdempotentAuditDispatchLedger | None) -> AuditVerdictPayload:
    if not isinstance(fields.get("repo"), str): raise ValueError("invalid repository")  # noqa: E701
    return audit_dispatch.validate_cloud_audit_publication_payload(fields, trusted_lanes=trusted_lanes, expected_repo=reconciler.client.allowlist.assert_allowed(fields["repo"]), ledger=ledger)
def _severity_counts_consistent(verdict: AuditVerdictPayload) -> bool:
    sev = verdict.severity_counts
    if sev is None:
        return True
    sev_sum = sum(sev.values())
    if sev_sum > 1_000_000 or (verdict.findings_count is not None and sev_sum != verdict.findings_count):
        return False
    if verdict.findings is not None:
        slice_len = len(verdict.findings)
        if sev_sum <= slice_len if verdict.findings_truncated else sev_sum < slice_len:
            return False
        slice_sev = {k: 0 for k in audit_dispatch.SEVERITY_COUNT_KEYS}
        for item in verdict.findings:
            if (s := str(item.get("severity") or "").strip().upper()) in slice_sev:
                slice_sev[s] += 1
        if any(sev.get(k, 0) < slice_sev[k] for k in slice_sev):
            return False
    return True
def _persisted_findings_count(verdict: AuditVerdictPayload) -> int | None:
    if not verdict.findings_truncated:
        if verdict.findings_count is not None:
            return verdict.findings_count
        if verdict.severity_counts is not None and _severity_counts_consistent(verdict):
            return sum(verdict.severity_counts.values())
        return len(verdict.findings) if verdict.findings is not None else None
    if not _severity_counts_consistent(verdict):
        return None
    slice_len = len(verdict.findings) if verdict.findings is not None else 0
    if verdict.findings_count is not None:
        return verdict.findings_count if (verdict.findings is None or verdict.findings_count > slice_len) else None
    return sum(verdict.severity_counts.values()) if verdict.severity_counts is not None else None
def _sanitized_telemetry_verdict(verdict: AuditVerdictPayload, persisted_count: int | None) -> AuditVerdictPayload:
    sev_ok = _severity_counts_consistent(verdict)
    if not verdict.findings_truncated:
        return verdict if sev_ok else replace(verdict, severity_counts=None)
    sev = verdict.severity_counts if (persisted_count is not None and sev_ok) else None
    return replace(verdict, findings_count=persisted_count, severity_counts=sev)
def _release(store: GateStateStore, token: str, wid: str, err_code: str | None = None) -> bool:
    try: store.release_publication_reservation(token, wid, abort_error_code=err_code); return True  # noqa: E701,E702
    except _STORE_ERRORS: return False  # noqa: E701
def handle_audit_verdict(sig_headers: Sequence[str], raw_body: bytes, *, reconciler: Reconciler, audit_verdict_secret: str, worker_token: str, state_store: GateStateStore | None, trusted_lanes: Sequence[str], audit_dispatch_ledger: IdempotentAuditDispatchLedger | None, on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None, telemetry_emitter: Any = _UNSET) -> tuple[int, dict[str, Any]]:
    sig_audit, sig_worker = verify_hmac_headers(sig_headers, raw_body, audit_verdict_secret), state_store is not None and verify_hmac_headers(sig_headers, raw_body, worker_token)
    if not (sig_audit or sig_worker): return 403, {"error": "invalid_signature"}  # noqa: E701
    try: pl = _parse_json(raw_body)  # noqa: E701
    except (ValueError, UnicodeError, RecursionError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    if state_store is not None and ("lease_token" in pl or "worker_id" in pl):
        if not sig_worker: return 403, {"error": "invalid_signature"}  # noqa: E701
        lease_token, worker_id, infra_error = pl.get("lease_token"), pl.get("worker_id"), pl.get("infra_error", False)
        if not isinstance(lease_token, str) or not lease_token or not isinstance(worker_id, str) or not worker_id or type(infra_error) is not bool: return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
        try:
            if infra_error:
                present = [k for k in _KEY_FIELDS if k in pl]
                if not set(pl).issubset(_INFRA_ERR_KEYS) or (present and len(present) != len(_KEY_FIELDS)): raise ValueError("invalid infra_error payload")  # noqa: E701
                ekey = AuditDispatchKey(pl["repo"], pl["pr_number"], pl["head_sha"], pl["lane"]) if present else None
                err_code = pl.get("error_code") or DEFAULT_INFRA_ERROR_CODE
                res = state_store.complete_job(lease_token, worker_id, infra_error=True, error_code=err_code, expected_key=ekey)
                if not res["ok"]:
                    return _lease_409(res)
                raw_retries = res.get("infra_retries")
                err_attempt = (raw_retries if res.get("status") == "requeued" else raw_retries + 1) if type(raw_retries) is int else None
                _emit_reviewer_telemetry_safe(telemetry_emitter, job=res.get("job"), infra_error=True, error_code=err_code, attempt=err_attempt, lease_token=lease_token)
                return 202, {"ok": True, "status": res["status"]}
            verdict = _validate_verdict(reconciler, {k: v for k, v in pl.items() if k not in {"lease_token", "worker_id", "infra_error"}}, trusted_lanes, None)
            ekey = AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)
            if not (rsv := state_store.reserve_lease_for_completion(lease_token, worker_id, expected_key=ekey))["ok"]: return _lease_409(rsv)  # noqa: E701
        except (GateStateStoreValidationError, ValueError, TypeError, RepositoryNotAllowedError, RecursionError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
        except _STORE_ERRORS: return _STORE_503  # noqa: E701
        cb, prev_pending, deferred = (on_audit_verdict or make_verdict_callback(reconciler)), getattr(_DEFER_PR_COMMENT_SYNC, "pending", None), []
        _DEFER_PR_COMMENT_SYNC.pending = deferred
        try: cb_res = cb(verdict)  # noqa: E701
        except _ShadowModeBlockedError: return (409, {"ok": False, "status": "superseded", "reason": "shadow_mode_blocked"}) if _release(state_store, lease_token, worker_id, "shadow_mode_blocked") else _STORE_503  # noqa: E701
        except _PrePublishLookupError: return (503, {"error": "audit_verdict_handler_failed", "retryable": True}) if _release(state_store, lease_token, worker_id) else _STORE_503  # noqa: E701
        except Exception: return 503, {"error": "audit_verdict_handler_failed", "retryable": False}  # noqa: E701
        finally: _DEFER_PR_COMMENT_SYNC.pending = prev_pending  # noqa: E701
        persisted_count = _persisted_findings_count(verdict)
        try: res = state_store.complete_job(lease_token, worker_id, verdict=verdict.verdict, digest=verdict.digest, summary=verdict.summary, findings_count=persisted_count, expected_key=ekey, from_publishing=True)  # noqa: E701
        except (GateStateStoreValidationError, ValueError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
        except _STORE_ERRORS: return _STORE_503  # noqa: E701
        if not res["ok"]:
            return _lease_409(res)
        _emit_reviewer_telemetry_safe(telemetry_emitter, verdict=_sanitized_telemetry_verdict(verdict, persisted_count), job=res.get("job"), lease_token=lease_token)
        if deferred:
            return 202, {"ok": True, "status": res["status"], "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha, "pr_comment_synced": False, "pr_comment_sync_scheduled": _flush_deferred_pr_comments(deferred)}
        pr_comment_synced = bool(cb_res.get("pr_comment_synced", False)) if isinstance(cb_res, Mapping) else False
        return 202, {"ok": True, "status": res["status"], "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha, "pr_comment_synced": pr_comment_synced}
    if not audit_verdict_secret or not sig_audit: return (400, {"error": "invalid_audit_verdict"}) if not audit_verdict_secret else (403, {"error": "invalid_signature"})  # noqa: E701
    try:
        verdict = _validate_verdict(reconciler, pl, trusted_lanes, audit_dispatch_ledger)
        if audit_dispatch_ledger is None and state_store is not None and not state_store.has_dispatched(AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)): raise ValueError("undispatched")  # noqa: E701
    except (ValueError, RepositoryNotAllowedError, RecursionError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    except _STORE_ERRORS: return _STORE_503  # noqa: E701
    prev_pending, deferred = getattr(_DEFER_PR_COMMENT_SYNC, "pending", None), []
    _DEFER_PR_COMMENT_SYNC.pending = deferred
    try: on_audit_verdict(verdict) if on_audit_verdict is not None else None  # noqa: E701
    except ValueError: return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    except Exception: return 503, {"error": "audit_verdict_handler_failed", "retryable": True}  # noqa: E701
    finally: _DEFER_PR_COMMENT_SYNC.pending = prev_pending  # noqa: E701
    _emit_reviewer_telemetry_safe(telemetry_emitter, verdict=_sanitized_telemetry_verdict(verdict, _persisted_findings_count(verdict)))
    if deferred: _flush_deferred_pr_comments(deferred)  # noqa: E701
    return 202, {"ok": True, "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha}
