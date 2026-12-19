"""Worker pool HTTP endpoints, signed DB policy sync, and state-store wiring."""
from __future__ import annotations

import hmac, math, sqlite3  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..context_store import strict_json
from . import audit_dispatch, policy_parity
from .audit_dispatch import AuditDispatchError, AuditDispatchKey, AuditVerdictPayload, IdempotentAuditDispatchLedger
from .auth import RepositoryNotAllowedError
from .dispatcher import DispatchReceipt, IdempotentAuditDispatcher, ReconciliationTask, TaskDispatchError
from .reconciler import Reconciler
from .state_store import GateStateStore, GateStateStoreError, GateStateStoreValidationError
from .webhook import verify_webhook_signature

WORKER_STATUS_SCHEMA, MAX_WORKER_REQUEST_BYTES, MAX_POLICY_SYNC_BYTES = "code_mower.workerStatus.v1", 65_536, 256 * 1024
MAX_CLAIM_WAIT_SECONDS, DEFAULT_INFRA_ERROR_CODE = 25.0, "worker_infra_error"
WORKER_POST_LIMITS: Mapping[str, int] = {"/worker/claim": MAX_WORKER_REQUEST_BYTES, "/worker/heartbeat": MAX_WORKER_REQUEST_BYTES, "/policy-sync": MAX_POLICY_SYNC_BYTES}
_CLAIM_KEYS, _HEARTBEAT_KEYS = frozenset({"worker_id", "version", "lanes", "host", "active_jobs", "wait_seconds"}), frozenset({"lease_token", "worker_id", "version", "lanes", "host", "active_jobs"})
_POLICY_SYNC_KEYS, _KEY_FIELDS = frozenset({"repo", "projection", "updated_by"}), ("repo", "pr_number", "head_sha", "lane")
_INFRA_ERR_KEYS, _STORE_ERRORS = frozenset({"lease_token", "worker_id", "infra_error", "error_code", *_KEY_FIELDS}), (GateStateStoreError, sqlite3.Error)
_STORE_503 = (503, {"error": "state_store_unavailable", "retryable": True})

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
def _lease_409(res: Mapping[str, Any]) -> tuple[int, dict[str, Any]]: return 409, {"ok": False, "status": res["status"], "reason": res["reason"]}  # noqa: E701
def build_readyz_worker_pool(state_store: GateStateStore) -> dict[str, Any]:
    online = [w for w in state_store.list_workers() if not w.get("stale")]
    return {"online_workers": len(online), "versions": sorted({str(w["version"]) for w in online if w.get("version")}), "queue": state_store.queue_summary()}
class _StateStoreAuditDispatcher(IdempotentAuditDispatcher):
    def __init__(self, state_store: GateStateStore) -> None:
        self._store = state_store
        super().__init__(lambda t: DispatchReceipt(True, "queued", t.task_id), ledger=_StateStoreDispatchLedger(state_store))
    def dispatch(self, task: ReconciliationTask, *, force_retry: bool = False) -> DispatchReceipt:
        if not isinstance(task, ReconciliationTask) or type(force_retry) is not bool: raise TaskDispatchError("invalid audit task or force_retry")  # noqa: E701
        try: enqueued, job = self._store.enqueue_job(AuditDispatchKey(task.repo, task.pr_number, task.head_sha, task.lane), force_retry=force_retry)  # noqa: E701
        except AuditDispatchError as exc: raise TaskDispatchError(str(exc)) from exc  # noqa: E701
        return DispatchReceipt(True, "queued" if enqueued else "deduped", task.task_id, result=job)
def build_state_store_audit_dispatcher(state_store: GateStateStore) -> IdempotentAuditDispatcher: return _StateStoreAuditDispatcher(state_store)  # noqa: E701
def make_verdict_callback(reconciler: Reconciler) -> Callable[[AuditVerdictPayload], None]:
    def _on_verdict(verdict: AuditVerdictPayload) -> None:
        client = reconciler.client
        eff_ctx = reconciler._effective_publish_context(verdict.repo, reconciler.publish_context_for_repo(verdict.repo), reconciler.get_repo_policy(verdict.repo))
        if reconciler.repo_publish_mode(verdict.repo) == "active" and eff_ctx == "code-mower/gate":
            if not (getattr(client, "_allow_checks_write", False) and "publish_audit_check_run" in client.profile.allowed_mutations):
                raise RuntimeError("audit check-run publication requires active_pr_ops with allow_checks_write")
            client.create_audit_check_run(verdict.repo, **verdict.to_check_run_payload())
        reconciler.invalidate_poll_freshness(verdict.repo, verdict.pr_number)
        if not reconciler.dispatcher.dispatch(ReconciliationTask.create(repo=verdict.repo, pr_number=verdict.pr_number, head_sha=verdict.head_sha, source="webhook", lane=verdict.lane, action="audit_verdict")).accepted:
            raise TaskDispatchError("reconciliation queue full")
    return _on_verdict
def wire_state_store(reconciler: Reconciler, state_store: GateStateStore, on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None) -> Callable[[AuditVerdictPayload], Any]:
    for slug, entry in state_store.list_repo_policies().items():
        if reconciler.client.allowlist.contains(slug) and (parsed := policy_parity.parse_repo_policy_projection(entry["policy"])).policy_error is None:
            reconciler.set_repo_policy(slug, parsed)
    if reconciler.audit_dispatcher is None:
        reconciler.set_audit_dispatcher(build_state_store_audit_dispatcher(state_store))
    return make_verdict_callback(reconciler) if on_audit_verdict is None else on_audit_verdict
def handle_worker_status(auth_headers: Sequence[str], *, state_store: GateStateStore, worker_token: str) -> tuple[int, dict[str, Any], dict[str, str] | None]:
    if not verify_bearer_token(auth_headers, worker_token):
        return 401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"}
    try:
        return 200, {"schema": WORKER_STATUS_SCHEMA, "workers": state_store.list_workers(), "queue": state_store.queue_summary(), "policy_count": len(state_store.list_repo_policies())}, None
    except _STORE_ERRORS:
        return *_STORE_503, None
def dispatch_worker_post(path: str, sig_headers: Sequence[str], raw_body: bytes, *, state_store: GateStateStore, worker_token: str, reconciler: Reconciler, policy_sync_token: str = "") -> tuple[int, dict[str, Any]]:
    if not verify_hmac_headers(sig_headers, raw_body, (policy_sync_token or worker_token) if path == "/policy-sync" else worker_token):
        return 403, {"error": "invalid_signature"}
    try:
        if path == "/worker/claim":
            pl = _parse_json(raw_body, _CLAIM_KEYS)
            raw_wait = pl.get("wait_seconds", 0.0)
            if not {"worker_id", "version", "lanes"}.issubset(pl) or isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(float(raw_wait)):
                raise ValueError("invalid claim")
            state_store.record_worker_heartbeat(pl["worker_id"], version=pl["version"], lanes=pl["lanes"], host=pl.get("host", ""), active_jobs=pl.get("active_jobs", 0))
            return 200, {"ok": True, "job": state_store.wait_for_job(pl["worker_id"], pl["lanes"], timeout_seconds=min(MAX_CLAIM_WAIT_SECONDS, max(0.0, float(raw_wait))), allowed_repos=reconciler.client.allowlist.repositories)}
        if path == "/worker/heartbeat":
            pl = _parse_json(raw_body, _HEARTBEAT_KEYS)
            if not {"lease_token", "worker_id"}.issubset(pl) or (pl.get("version") is not None) != (pl.get("lanes") is not None):
                raise ValueError("invalid heartbeat")
            if pl.get("version") is not None:
                state_store.record_worker_heartbeat(pl["worker_id"], version=pl["version"], lanes=pl["lanes"], host=pl.get("host", ""), active_jobs=pl.get("active_jobs", 0))
            return 200, state_store.heartbeat_job(pl["lease_token"], pl["worker_id"])
        if path == "/policy-sync":
            pl = _parse_json(raw_body, _POLICY_SYNC_KEYS)
            if not isinstance(pl.get("repo"), str) or not isinstance(pl.get("projection"), Mapping):
                raise ValueError("missing repo or projection")
            slug = reconciler.client.allowlist.assert_allowed(pl["repo"])
            if (parsed := policy_parity.parse_repo_policy_projection(pl["projection"])).policy_error is not None:
                raise ValueError(parsed.policy_error)
            with reconciler._policy_lock:
                saved = state_store.upsert_repo_policy(slug, pl["projection"], updated_by=pl.get("updated_by", "policy-sync"))
                reconciler.set_repo_policy(slug, parsed)
            return 200, {"ok": True, "repo": saved["repo"], "updated_at": saved["updated_at"]}
    except RepositoryNotAllowedError:
        return 403, {"error": "repo_not_allowed"}
    except (GateStateStoreValidationError, ValueError, TypeError, RecursionError):
        return 400, {"error": f"invalid_{path.strip('/').replace('/', '_').replace('-', '_')}"}
    except _STORE_ERRORS:
        return _STORE_503
    return 404, {"error": "not_found"}
def _run_callback(cb: Callable[[AuditVerdictPayload], Any] | None, verdict: AuditVerdictPayload) -> tuple[int, dict[str, Any]] | None:
    try:
        if cb is not None: cb(verdict)  # noqa: E701
    except ValueError: return 400, {"error": "invalid_audit_verdict"}  # noqa: E701
    except Exception: return 503, {"error": "audit_verdict_handler_failed", "retryable": True}  # noqa: E701
    return None
def _validate_verdict(reconciler: Reconciler, fields: Mapping[str, Any], trusted_lanes: Sequence[str], ledger: IdempotentAuditDispatchLedger | None) -> AuditVerdictPayload:
    if not isinstance(fields.get("repo"), str): raise ValueError("invalid repository")  # noqa: E701
    return audit_dispatch.validate_cloud_audit_publication_payload(fields, trusted_lanes=trusted_lanes, expected_repo=reconciler.client.allowlist.assert_allowed(fields["repo"]), ledger=ledger)
def handle_audit_verdict(sig_headers: Sequence[str], raw_body: bytes, *, reconciler: Reconciler, audit_verdict_secret: str, worker_token: str, state_store: GateStateStore | None, trusted_lanes: Sequence[str], audit_dispatch_ledger: IdempotentAuditDispatchLedger | None, on_audit_verdict: Callable[[AuditVerdictPayload], Any] | None) -> tuple[int, dict[str, Any]]:
    sig_audit, sig_worker = verify_hmac_headers(sig_headers, raw_body, audit_verdict_secret), state_store is not None and verify_hmac_headers(sig_headers, raw_body, worker_token)
    if not (sig_audit or sig_worker):
        return 403, {"error": "invalid_signature"}
    try:
        pl = _parse_json(raw_body)
    except (ValueError, UnicodeError, RecursionError):
        return 400, {"error": "invalid_audit_verdict"}
    if state_store is not None and ("lease_token" in pl or "worker_id" in pl):
        lease_token, worker_id, infra_error = pl.get("lease_token"), pl.get("worker_id"), pl.get("infra_error", False)
        if not isinstance(lease_token, str) or not lease_token or not isinstance(worker_id, str) or not worker_id or type(infra_error) is not bool:
            return 400, {"error": "invalid_audit_verdict"}
        try:
            if infra_error:
                present = [k for k in _KEY_FIELDS if k in pl]
                if not set(pl).issubset(_INFRA_ERR_KEYS) or (present and len(present) != len(_KEY_FIELDS)):
                    raise ValueError("invalid infra_error payload")
                ekey = AuditDispatchKey(pl["repo"], pl["pr_number"], pl["head_sha"], pl["lane"]) if present else None
                res = state_store.complete_job(lease_token, worker_id, infra_error=True, error_code=pl.get("error_code") or DEFAULT_INFRA_ERROR_CODE, expected_key=ekey)
                return (202, {"ok": True, "status": res["status"]}) if res["ok"] else _lease_409(res)
            verdict = _validate_verdict(reconciler, {k: v for k, v in pl.items() if k not in {"lease_token", "worker_id", "infra_error"}}, trusted_lanes, None)
            ekey = AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)
            if not (check := state_store.validate_lease(lease_token, worker_id, expected_key=ekey))["ok"]:
                return _lease_409(check)
        except (GateStateStoreValidationError, ValueError, TypeError, RepositoryNotAllowedError, RecursionError):
            return 400, {"error": "invalid_audit_verdict"}
        except _STORE_ERRORS:
            return _STORE_503
        if (err := _run_callback(on_audit_verdict, verdict)) is not None:
            return err
        try:
            res = state_store.complete_job(lease_token, worker_id, verdict=verdict.verdict, digest=verdict.digest, summary=verdict.summary, findings_count=verdict.findings_count or 0, expected_key=ekey)
        except (GateStateStoreValidationError, ValueError):
            return 400, {"error": "invalid_audit_verdict"}
        except _STORE_ERRORS:
            return _STORE_503
        return (202, {"ok": True, "status": res["status"], "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha}) if res["ok"] else _lease_409(res)
    if not audit_verdict_secret or not sig_audit:
        return (400, {"error": "invalid_audit_verdict"}) if not audit_verdict_secret else (403, {"error": "invalid_signature"})
    try:
        verdict = _validate_verdict(reconciler, pl, trusted_lanes, audit_dispatch_ledger)
        if audit_dispatch_ledger is None and state_store is not None and not state_store.has_dispatched(AuditDispatchKey(verdict.repo, verdict.pr_number, verdict.head_sha, verdict.lane)):
            raise ValueError("undispatched legacy verdict")
    except (ValueError, RepositoryNotAllowedError, RecursionError):
        return 400, {"error": "invalid_audit_verdict"}
    except _STORE_ERRORS:
        return _STORE_503
    return err if (err := _run_callback(on_audit_verdict, verdict)) is not None else (202, {"ok": True, "lane": verdict.lane, "verdict": verdict.verdict, "head_sha": verdict.head_sha})
