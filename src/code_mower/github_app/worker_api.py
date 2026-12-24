"""Worker pool HTTP endpoints and state-store wiring."""
from __future__ import annotations

import hmac, math, sqlite3  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..context_store import strict_json
from . import audit_dispatch, policy_parity
from .audit_dispatch import AuditDispatchError, AuditDispatchKey, AuditVerdictPayload, IdempotentAuditDispatchLedger
from .auth import GitHubAppAuthError, GitHubAppRateLimitError, MutationsHaltedError, RepositoryNotAllowedError
from .dispatcher import DispatchReceipt, IdempotentAuditDispatcher, ReconciliationTask, TaskDispatchError
from .reconciler import Reconciler
from .state_store import GateStateStore, GateStateStoreError, GateStateStoreValidationError
from .webhook import verify_webhook_signature

WORKER_STATUS_SCHEMA, MAX_WORKER_REQUEST_BYTES = "code_mower.workerStatus.v1", 65_536
MAX_CLAIM_WAIT_SECONDS, DEFAULT_INFRA_ERROR_CODE = 25.0, "worker_infra_error"
WORKER_POST_LIMITS: Mapping[str, int] = {
    "/worker/claim": MAX_WORKER_REQUEST_BYTES,
    "/worker/heartbeat": MAX_WORKER_REQUEST_BYTES,
    "/worker/drain": MAX_WORKER_REQUEST_BYTES,
    "/worker/resume": MAX_WORKER_REQUEST_BYTES,
}
WORKER_CONTROL_PATHS: frozenset[str] = frozenset({"/worker/drain", "/worker/resume"})
_CLAIM_KEYS, _HEARTBEAT_KEYS = frozenset({"worker_id", "version", "lanes", "host", "active_jobs", "wait_seconds"}), frozenset({"lease_token", "worker_id", "version", "lanes", "host", "active_jobs"})
_DRAIN_KEYS, _RESUME_KEYS = frozenset({"worker_id", "reason", "requested_by", "if_not_draining"}), frozenset({"worker_id", "expected_requested_by"})
_KEY_FIELDS = ("repo", "pr_number", "head_sha", "lane")
_INFRA_ERR_KEYS, _STORE_ERRORS = frozenset({"lease_token", "worker_id", "infra_error", "error_code", *_KEY_FIELDS}), (GateStateStoreError, sqlite3.Error)
_STORE_503 = (503, {"error": "state_store_unavailable", "retryable": True})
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
def _has_matching_check_run(client: Any, repo: str, payload: Mapping[str, Any], app_slug: str) -> bool:
    out = payload.get("output") or {}
    return any(isinstance(r, Mapping) and isinstance(app := r.get("app"), Mapping) and str(app.get("slug") or "").strip().lower() == app_slug and r.get("name") == payload["name"] and r.get("status") == payload["status"] and r.get("conclusion") == payload["conclusion"] and (r.get("details_url") or "") == (payload.get("details_url") or "") and isinstance(ro := r.get("output"), Mapping) and ro.get("title") == out.get("title") and ro.get("summary") == out.get("summary") and (ro.get("text") or "") == (out.get("text") or "") for r in client.list_check_runs(repo, payload["head_sha"]))
def make_verdict_callback(reconciler: Reconciler) -> Callable[[AuditVerdictPayload], None]:
    def _on_verdict(verdict: AuditVerdictPayload) -> None:
        if not _can_publish_verdict(reconciler, verdict.repo):
            if reconciler.client.profile.name == "shadow" or reconciler.repo_publish_mode(verdict.repo) != "active" or reconciler._effective_publish_context(verdict.repo, reconciler.publish_context_for_repo(verdict.repo), reconciler.get_repo_policy(verdict.repo)) != "code-mower/gate": raise _ShadowModeBlockedError("shadow_mode_blocked")  # noqa: E701
            raise RuntimeError("audit check-run publication requires active_pr_ops with allow_checks_write and trusted app_slug")
        payload, app_slug = verdict.to_check_run_payload(), (getattr(reconciler.client.token_provider.config, "app_slug", None) or "").strip().lower()
        try: exists = _has_matching_check_run(reconciler.client, verdict.repo, payload, app_slug)  # noqa: E701
        except Exception as exc: raise _PrePublishLookupError(str(exc)) from exc  # noqa: E701
        if not exists: reconciler.client.create_audit_check_run(verdict.repo, **payload)  # noqa: E701
        reconciler.invalidate_poll_freshness(verdict.repo, verdict.pr_number)
        try: reconciler.dispatcher.dispatch(ReconciliationTask.create(repo=verdict.repo, pr_number=verdict.pr_number, head_sha=verdict.head_sha, source="webhook", lane=verdict.lane, action="audit_verdict"))  # noqa: E701
        except Exception: pass  # noqa: E701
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
def handle_worker_drain_control(path: str, auth_headers: Sequence[str], raw_body: bytes, *, state_store: GateStateStore, worker_token: str) -> tuple[int, dict[str, Any], dict[str, str] | None]:
    if path not in WORKER_CONTROL_PATHS:
        return 404, {"error": "not_found"}, None
    if not verify_bearer_token(auth_headers, worker_token):
        return 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}
    try:
        if path == "/worker/drain":
            pl = _parse_optional_json(raw_body, _DRAIN_KEYS)
            res = state_store.set_worker_drain(pl.get("worker_id", "*"), draining=True, reason=pl.get("reason", ""), requested_by=pl.get("requested_by", "operator"), if_not_draining=pl.get("if_not_draining", False))
            if res.get("conflict"):
                return 409, {"ok": False, "error": res["conflict"], "worker_id": res["worker_id"], "draining": res["draining"], "in_flight_jobs": res["in_flight_jobs"]}, None
            return 200, {"ok": True, **res}, None
        pl = _parse_optional_json(raw_body, _RESUME_KEYS)
        if "expected_requested_by" in pl and not isinstance(pl["expected_requested_by"], str):
            raise ValueError("invalid expected_requested_by")
        exp_by = pl.get("expected_requested_by")
        res = state_store.set_worker_drain(pl.get("worker_id", "*"), draining=False, expected_requested_by=exp_by)
        if res.get("conflict"):
            return 409, {"ok": False, "error": res["conflict"], **({"canceled": True} if res.get("canceled") else {}), "worker_id": res["worker_id"], "draining": res["draining"], "in_flight_jobs": res["in_flight_jobs"]}, None
        return 200, {"ok": True, "worker_id": res["worker_id"], "draining": res["draining"], "in_flight_jobs": res["in_flight_jobs"], **({"resumed_at": res["resumed_at"]} if (exp_by is not None and "resumed_at" in res) else {})}, None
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
            raw_wait = pl.get("wait_seconds", 0.0)
            if not {"worker_id", "version", "lanes"}.issubset(pl) or isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(float(raw_wait)): raise ValueError("invalid claim")  # noqa: E701
            state_store.record_worker_heartbeat(pl["worker_id"], version=pl["version"], lanes=pl["lanes"], host=pl.get("host", ""), active_jobs=pl.get("active_jobs", 0))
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
            ver, lanes, host, active = pl.get("version"), pl.get("lanes"), pl.get("host"), pl.get("active_jobs")
            if not {"lease_token", "worker_id"}.issubset(pl) or (ver is not None and (not isinstance(ver, str) or not ver.strip() or len(ver.strip()) > 64)) or (lanes is not None and (ver is None or not isinstance(lanes, list) or not all(isinstance(x, str) for x in lanes))) or (host is not None and (not isinstance(host, str) or len(host) > 253)) or (active is not None and (type(active) is not int or active < 0)): raise ValueError("invalid heartbeat")  # noqa: E701
            if ver is not None and lanes is not None: state_store.record_worker_heartbeat(pl["worker_id"], version=ver, lanes=lanes, host=host or "", active_jobs=0 if active is None else active)  # noqa: E701
            else: state_store.touch_worker_heartbeat(pl["worker_id"], active_jobs=active)  # noqa: E701
            return 200, state_store.heartbeat_job(pl["lease_token"], pl["worker_id"])
    except RepositoryNotAllowedError: return 403, {"error": "repo_not_allowed"}  # noqa: E701
    except (GateStateStoreValidationError, ValueError, TypeError, RecursionError): return 400, {"error": f"invalid_{path.strip('/').replace('/', '_').replace('-', '_')}"}  # noqa: E701
    except _STORE_ERRORS: return _STORE_503  # noqa: E701
    return 404, {"error": "not_found"}
def _validate_verdict(reconciler: Reconciler, fields: Mapping[str, Any], trusted_lanes: Sequence[str], ledger: IdempotentAuditDispatchLedger | None) -> AuditVerdictPayload:
    if not isinstance(fields.get("repo"), str): raise ValueError("invalid repository")  # noqa: E701
    return audit_dispatch.validate_cloud_audit_publication_payload(fields, trusted_lanes=trusted_lanes, expected_repo=reconciler.client.allowlist.assert_allowed(fields["repo"]), ledger=ledger)
def _release(store: GateStateStore, token: str, wid: str, err_code: str | None = None) -> bool:
    try: store.release_publication_reservation(token, wid, abort_error_code=err_code); return True  # noqa: E701,E702
    except _STORE_ERRORS: return False  # noqa: E701
def handle_audit_verdict(sig_headers: Sequence[str], raw_body: bytes, *, reconciler: Reconciler, audit_verdict_secret: str, worker_token: str, state_store: GateStateStore | None, trusted_lanes: Sequence[str], audit_dispatch_ledger: IdempotentAuditDispatchLedger | None, on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None) -> tuple[int, dict[str, Any]]:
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
                res = state_store.complete_job(lease_token, worker_id, infra_error=True, error_code=pl.get("error_code") or DEFAULT_INFRA_ERROR_CODE, expected_key=ekey)
                return (202, {"ok": True, "status": res["status"]}) if res["ok"] else _lease_409(res)
            verdict = _validate_verdict(reconciler, {k: v for k, v in pl.items() if k not in {"lease_token", "worker_id", "infra_error"}}, trusted_lanes, None)
            ekey = AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)
            if not (rsv := state_store.reserve_lease_for_completion(lease_token, worker_id, expected_key=ekey))["ok"]: return _lease_409(rsv)  # noqa: E701
        except (GateStateStoreValidationError, ValueError, TypeError, RepositoryNotAllowedError, RecursionError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
        except _STORE_ERRORS: return _STORE_503  # noqa: E701
        try: (on_audit_verdict or make_verdict_callback(reconciler))(verdict)  # noqa: E701
        except _ShadowModeBlockedError: return (409, {"ok": False, "status": "superseded", "reason": "shadow_mode_blocked"}) if _release(state_store, lease_token, worker_id, "shadow_mode_blocked") else _STORE_503  # noqa: E701
        except _PrePublishLookupError: return (503, {"error": "audit_verdict_handler_failed", "retryable": True}) if _release(state_store, lease_token, worker_id) else _STORE_503  # noqa: E701
        except Exception: return 503, {"error": "audit_verdict_handler_failed", "retryable": False}  # noqa: E701
        try: res = state_store.complete_job(lease_token, worker_id, verdict=verdict.verdict, digest=verdict.digest, summary=verdict.summary, findings_count=verdict.findings_count if verdict.findings_count is not None else len(verdict.findings or ()), expected_key=ekey, from_publishing=True)  # noqa: E701
        except (GateStateStoreValidationError, ValueError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
        except _STORE_ERRORS: return _STORE_503  # noqa: E701
        return (202, {"ok": True, "status": res["status"], "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha}) if res["ok"] else _lease_409(res)
    if not audit_verdict_secret or not sig_audit: return (400, {"error": "invalid_audit_verdict"}) if not audit_verdict_secret else (403, {"error": "invalid_signature"})  # noqa: E701
    try:
        verdict = _validate_verdict(reconciler, pl, trusted_lanes, audit_dispatch_ledger)
        if audit_dispatch_ledger is None and state_store is not None and not state_store.has_dispatched(AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)): raise ValueError("undispatched")  # noqa: E701
    except (ValueError, RepositoryNotAllowedError, RecursionError): return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    except _STORE_ERRORS: return _STORE_503  # noqa: E701
    try: on_audit_verdict(verdict) if on_audit_verdict is not None else None  # noqa: E701
    except ValueError: return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    except Exception: return 503, {"error": "audit_verdict_handler_failed", "retryable": True}  # noqa: E701
    return 202, {"ok": True, "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha}
