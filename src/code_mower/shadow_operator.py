"""Observe-only single-tenant Shadow Operator cycle and Board lifecycle projection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import re
import sys
from typing import Any

from code_mower import __version__
from code_mower.operator_store import (
    ActionIntent, IdempotencyConflictError, LeaseContentionError, LeaseRecord, OperatorStore,
    StaleFencingTokenError, StoreSchemaError, StoreValidationError, _SECRET_RE, _req_num, _req_str,
    _serialize_metadata,
)
from code_mower.operator_store_ops import (
    TERMINAL_WORK_STATES, _PERSONAL_PATH_RE, _build_projection_in_tx, _decode_redacted_json,
    _finite_float, _read_tx, _redact_str, redact_metadata,
)

LIFECYCLE_VIEW_SCHEMA = "code_mower.operatorLifecycleView.v1"
SHADOW_OBSERVATION_SCHEMA = "code_mower.shadowObservation.v1"
GATE_STATES = ("ready", "waiting", "needs_fix", "needs_you", "stale", "eval_failed")
RETIRE_OUTCOMES = ("completed", "cancelled")
ACTION_NEEDED_VALUES = ("none", "wait_for_reviews", "fix_findings", "owner_decision", "reconcile_failed_eval")
_GATE_STATE_SET, _ACTION_NEEDED_SET, _RETIRE_OUTCOME_SET = frozenset(GATE_STATES), frozenset(ACTION_NEEDED_VALUES), frozenset(RETIRE_OUTCOMES)
_GATE_PRIORITY = {"needs_you": 0, "eval_failed": 1, "needs_fix": 2, "stale": 3, "waiting": 4, "ready": 5}
_INTENT_PAYLOAD_KEYS = ("schema", "observe_only", "repo", "pr_number", "head_sha", "gate_state", "pending_lanes", "blocked_lanes", "action_needed")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_LEASE_STATUS_MAP = {"active": "active", "in_renewal_gap": "renewal_gap", "expired": "expired", "clock_skew": "expired", "released": "unleased"}


def _req_repo(value: Any) -> str:
    raw = _req_str("repo", value)
    if _SECRET_RE.search(raw):
        raise StoreValidationError("repo must match 'owner/name' without secret material")
    repo = raw.strip().lower()
    if not _REPO_RE.fullmatch(repo):
        raise StoreValidationError("repo must match 'owner/name' without secret material")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise StoreValidationError("repo segments must not be '.' or '..'")
    return repo

def _req_pr_number(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise StoreValidationError("pr_number must be a positive integer")
    return value

def _req_sha(value: Any) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise StoreValidationError("head_sha must be a 40- or 64-character lowercase hex digest")
    return value

def _req_enum(name: str, value: Any, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise StoreValidationError(f"{name} must be one of {sorted(allowed)}")
    return value

def _finite_opt(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        if math.isfinite(val):
            return val
    return None

def _req_lanes(name: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise StoreValidationError(f"{name} must be a tuple of lane names")
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        lane = _req_str(name, item)
        if len(lane) > 128 or _SECRET_RE.search(lane) or _PERSONAL_PATH_RE.search(lane) or lane in seen:
            raise StoreValidationError(f"{name} contains invalid, sensitive, or duplicate lane name")
        seen.add(lane)
        out.append(lane)
    return tuple(out)


@dataclass(frozen=True)
class ObservedPrSnapshot:
    """Validated metadata-only PR gate snapshot for observe-only ingestion."""

    repo: str
    pr_number: int
    head_sha: str
    gate_state: str
    observed_at: float
    pending_lanes: tuple[str, ...] = ()
    blocked_lanes: tuple[str, ...] = ()
    action_needed: str = "none"

    def __post_init__(self) -> None:
        repo, pr_number = _req_repo(self.repo), _req_pr_number(self.pr_number)
        if len(f"pr:{repo}#{pr_number}") > 256:
            raise StoreValidationError("derived work_key exceeds 256 characters")
        for field, val in (
            ("repo", repo), ("pr_number", pr_number), ("head_sha", _req_sha(self.head_sha)),
            ("gate_state", _req_enum("gate_state", self.gate_state, _GATE_STATE_SET)),
            ("observed_at", _req_num("observed_at", self.observed_at, positive=False)),
            ("pending_lanes", _req_lanes("pending_lanes", self.pending_lanes)),
            ("blocked_lanes", _req_lanes("blocked_lanes", self.blocked_lanes)),
            ("action_needed", _req_enum("action_needed", self.action_needed, _ACTION_NEEDED_SET)),
        ):
            object.__setattr__(self, field, val)

    @property
    def work_key(self) -> str: return f"pr:{self.repo}#{self.pr_number}"

    def to_intent_payload(self) -> dict[str, Any]:
        return redact_metadata({
            "schema": SHADOW_OBSERVATION_SCHEMA, "observe_only": True, "repo": self.repo,
            "pr_number": self.pr_number, "head_sha": self.head_sha, "gate_state": self.gate_state,
            "pending_lanes": list(self.pending_lanes), "blocked_lanes": list(self.blocked_lanes),
            "action_needed": self.action_needed,
        })

    def to_metadata(self) -> dict[str, Any]:
        return {**self.to_intent_payload(), "observed_at": self.observed_at, "retired": False}


@dataclass(frozen=True)
class ShadowTickResult:
    """Deterministic outcome of one observe-only Shadow Operator cycle."""

    lease_key: str
    owner_id: str
    status: str
    lease_acquired: bool
    fencing_token: int | None
    observed_at: float
    items_recorded: int
    items_unchanged: int
    intents_recorded: int
    intents_reconciled: int = 0
    observe_only: bool = True
    side_effects_executed: int = 0


def _observation_idempotency_key(lease_key: str, work_key: str, payload: Mapping[str, Any]) -> str:
    canonical = json.dumps({"lease_key": lease_key, "payload": payload, "work_key": work_key}, allow_nan=False, separators=(",", ":"), sort_keys=True)
    return f"shadow-observe:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:40]}"


class ShadowOperator:
    """Single-tenant observe-only shadow operator backed by fenced OperatorStore leases."""

    def __init__(
        self, store: OperatorStore, *, lease_key: str, owner_id: str,
        ttl_seconds: float = 60.0, renewal_seconds: float | None = None, stale_after_seconds: float = 300.0,
    ) -> None:
        if not isinstance(store, OperatorStore):
            raise StoreValidationError("store must be an OperatorStore")
        self._store = store
        self._lease_key, self._owner_id = _req_str("lease_key", lease_key), _req_str("owner_id", owner_id)
        self._ttl_seconds = _req_num("ttl_seconds", ttl_seconds, positive=True)
        self._stale_after_seconds = _req_num("stale_after_seconds", stale_after_seconds, positive=True)
        self._renewal_seconds: float | None = None
        if renewal_seconds is not None:
            ren = _req_num("renewal_seconds", renewal_seconds, positive=True)
            if ren >= self._ttl_seconds:
                raise StoreValidationError("renewal_seconds must be strictly less than ttl_seconds")
            self._renewal_seconds = ren
        self._lease: LeaseRecord | None = None

    @property
    def lease_key(self) -> str: return self._lease_key
    @property
    def owner_id(self) -> str: return self._owner_id
    @property
    def stale_after_seconds(self) -> float: return self._stale_after_seconds
    @property
    def current_lease(self) -> LeaseRecord | None: return self._lease

    def release_lease(self) -> bool:
        if self._lease is None:
            return False
        released = self._store.release_lease(self._lease_key, self._owner_id, self._lease.fencing_token)
        self._lease = None
        return released

    def retire_pr(self, repo: str, pr_number: int, *, outcome: str = "completed") -> bool:
        """Transition a closed/merged PR work item to a terminal state eligible for retention pruning."""
        norm_repo, pr_num = _req_repo(repo), _req_pr_number(pr_number)
        out = _req_enum("outcome", outcome, _RETIRE_OUTCOME_SET)
        work_key = f"pr:{norm_repo}#{pr_num}"
        if len(work_key) > 256:
            raise StoreValidationError("derived work_key exceeds 256 characters")
        lease = self._acquire_or_renew_lease()
        if lease is None:
            return False
        existing = self._store.get_work_item(work_key)
        if existing is None or existing.lease_key != lease.lease_key:
            return False
        try:
            for intent in self._store.list_uncertain_intents(work_key=work_key, lease_key=lease.lease_key):
                if intent.action_type == "shadow_observe":
                    self._reconcile_uncertain_intent(lease, intent)
            with self._store._fenced_tx(lease.lease_key, lease.owner_id, lease.fencing_token) as (conn, lkey, token, ts):
                row = conn.execute("SELECT lease_key, state, payload_metadata_json, updated_at FROM work_items WHERE work_key=?", (work_key,)).fetchone()
                if row is None or row["lease_key"] != lkey:
                    return False
                existing_meta = json.loads(row["payload_metadata_json"])
                meta_map = existing_meta if isinstance(existing_meta, Mapping) else {}
                prev_ret, prev_obs, prev_upd = _finite_opt(meta_map.get("retired_at")), _finite_opt(meta_map.get("observed_at")), _finite_opt(row["updated_at"])
                min_marks = [x for x in (prev_obs, prev_ret, prev_upd) if x is not None]
                if (
                    str(row["state"]) == out
                    and meta_map.get("retired") is True
                    and meta_map.get("retired_outcome") == out
                    and prev_ret is not None
                    and prev_upd is not None
                    and (not min_marks or prev_ret >= max(min_marks))
                    and prev_upd >= prev_ret
                ):
                    return True
                retired_at = max(x for x in (ts, prev_obs, prev_ret, prev_upd) if x is not None)
                meta = {**meta_map, "retired": True, "retired_outcome": out, "retired_at": retired_at}
                cur = conn.execute(
                    "UPDATE work_items SET state=?, payload_metadata_json=?, fencing_token=?, updated_at=? WHERE work_key=? AND lease_key=?",
                    (out, _serialize_metadata(meta), token, retired_at, work_key, lkey),
                )
                if cur.rowcount != 1:
                    raise StaleFencingTokenError(f"work_key {work_key!r} is owned by a different lease scope than {lkey!r}")
                return True
        except StaleFencingTokenError:
            self._lease = None
            raise

    def _acquire_or_renew_lease(self) -> LeaseRecord | None:
        if self._lease is not None:
            try:
                self._lease = self._store.renew_lease(self._lease_key, self._owner_id, self._lease.fencing_token, ttl_seconds=self._ttl_seconds, renewal_seconds=self._renewal_seconds)
                return self._lease
            except StaleFencingTokenError:
                self._lease = None
        try:
            self._lease = self._store.acquire_lease(self._lease_key, self._owner_id, ttl_seconds=self._ttl_seconds, renewal_seconds=self._renewal_seconds)
            return self._lease
        except LeaseContentionError:
            self._lease = None
            return None

    def _reconcile_uncertain_intent(self, lease: LeaseRecord, intent: ActionIntent, *, settle_unmatched: bool = True) -> bool:
        with self._store._fenced_tx(lease.lease_key, lease.owner_id, lease.fencing_token) as (conn, lkey, token, ts):
            ai = conn.execute("SELECT status, lease_key, work_key, action_type, request_digest FROM action_intents WHERE idempotency_key=?", (intent.idempotency_key,)).fetchone()
            if ai is None or ai["lease_key"] != lkey or ai["action_type"] != "shadow_observe" or ai["status"] not in ("pending", "reconciling"):
                return False
            wi = conn.execute("SELECT lease_key, payload_metadata_json FROM work_items WHERE work_key=?", (ai["work_key"],)).fetchone()
            matched = False
            if wi is not None and wi["lease_key"] == lkey:
                try:
                    raw_meta = json.loads(wi["payload_metadata_json"])
                except (TypeError, json.JSONDecodeError):
                    raw_meta = None
                if isinstance(raw_meta, Mapping) and all(k in raw_meta for k in _INTENT_PAYLOAD_KEYS):
                    persisted = {k: raw_meta[k] for k in _INTENT_PAYLOAD_KEYS}
                    try:
                        matched = self._store._compute_request_digest(str(ai["work_key"]), "shadow_observe", persisted, None) == str(ai["request_digest"])
                    except StoreValidationError:
                        matched = False
            if not matched and not settle_unmatched:
                return False
            status = "succeeded" if matched else "failed"
            outcome: dict[str, Any] = {"reconciled": True, "observe_only": True, "side_effects_executed": 0}
            if not matched:
                outcome["reason"] = "observation_not_persisted"
            conn.execute(
                "UPDATE action_intents SET status=?, settled_fencing_token=?, outcome_metadata_json=?, updated_at=? WHERE idempotency_key=? AND lease_key=?",
                (status, token, _serialize_metadata(outcome), ts, intent.idempotency_key, lkey),
            )
            return True

    def _apply_observation_atomic(
        self, lease: LeaseRecord, snap: ObservedPrSnapshot, work_key: str,
        payload: Mapping[str, Any], intent_payload: Mapping[str, Any],
    ) -> tuple[bool, bool, bool]:
        encoded_payload = _serialize_metadata(payload)
        base_key = _observation_idempotency_key(lease.lease_key, work_key, intent_payload)
        digest = self._store._compute_request_digest(work_key, "shadow_observe", intent_payload, None)
        outcome_json = _serialize_metadata({"observe_only": True, "side_effects_executed": 0, "gate_state": snap.gate_state})
        with self._store._fenced_tx(lease.lease_key, lease.owner_id, lease.fencing_token) as (conn, lkey, token, ts):
            self._store._assert_work_scope(conn, work_key, lkey)
            row = conn.execute("SELECT state, payload_metadata_json, updated_at FROM work_items WHERE work_key=?", (work_key,)).fetchone()
            existing_meta = json.loads(row["payload_metadata_json"]) if row is not None else None
            meta_map = existing_meta if isinstance(existing_meta, Mapping) else {}
            existing_state = str(row["state"]) if row is not None else None
            is_exact = row is not None and existing_state == snap.gate_state and existing_meta == payload
            if row is not None and not is_exact:
                if existing_state in TERMINAL_WORK_STATES or meta_map.get("retired") is True:
                    marks = [x for x in (_finite_opt(meta_map.get("retired_at")), _finite_opt(meta_map.get("observed_at")), _finite_opt(row["updated_at"])) if x is not None]
                    if marks and snap.observed_at <= max(marks):
                        return False, False, False
                prev_obs = _finite_opt(meta_map.get("observed_at"))
                if prev_obs is not None and prev_obs >= snap.observed_at:
                    return False, False, False
            if not is_exact:
                prev_upd = _finite_opt(row["updated_at"]) if row is not None else None
                effective_updated_at = max(ts, prev_upd) if prev_upd is not None else ts
                cur = conn.execute(
                    "INSERT INTO work_items (work_key, lease_key, state, payload_metadata_json, fencing_token, updated_at) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(work_key) DO UPDATE SET state=excluded.state, payload_metadata_json=excluded.payload_metadata_json, "
                    "fencing_token=excluded.fencing_token, updated_at=excluded.updated_at WHERE work_items.lease_key=excluded.lease_key",
                    (work_key, lkey, snap.gate_state, encoded_payload, token, effective_updated_at),
                )
                if cur.rowcount != 1:
                    raise StaleFencingTokenError(f"work_key {work_key!r} is owned by a different lease scope than {lkey!r}")
            retry_idx = 0
            while True:
                ikey = base_key if retry_idx == 0 else f"{base_key}:r{retry_idx}"
                if len(ikey) > 256:
                    raise StoreValidationError("observation retry idempotency_key exceeds 256 characters")
                existing_ai = conn.execute("SELECT * FROM action_intents WHERE idempotency_key=?", (ikey,)).fetchone()
                if existing_ai is None:
                    conn.execute(
                        "INSERT INTO action_intents (idempotency_key, lease_key, work_key, action_type, request_digest, status, fencing_token, settled_fencing_token, outcome_metadata_json, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,'succeeded',?,?,?,?,?)",
                        (ikey, lkey, work_key, "shadow_observe", digest, token, token, outcome_json, ts, ts),
                    )
                    return (not is_exact), True, False
                if existing_ai["lease_key"] != lkey:
                    raise StaleFencingTokenError(f"idempotency_key {ikey!r} belongs to lease {existing_ai['lease_key']!r}, not {lkey!r}")
                if existing_ai["work_key"] != work_key or existing_ai["action_type"] != "shadow_observe" or existing_ai["request_digest"] != digest:
                    raise IdempotencyConflictError(f"idempotency_key {ikey!r} already bound to different work/action/request_digest")
                if existing_ai["status"] == "succeeded":
                    return (not is_exact), False, False
                if existing_ai["status"] in ("pending", "reconciling"):
                    reconciled_json = _serialize_metadata({"reconciled": True, "observe_only": True, "side_effects_executed": 0, "gate_state": snap.gate_state})
                    conn.execute(
                        "UPDATE action_intents SET status='succeeded', settled_fencing_token=?, outcome_metadata_json=?, updated_at=? WHERE idempotency_key=? AND lease_key=?",
                        (token, reconciled_json, ts, ikey, lkey),
                    )
                    return (not is_exact), False, True
                retry_idx += 1

    def tick_observe(self, observations: Sequence[ObservedPrSnapshot]) -> ShadowTickResult:
        """Persist validated PR snapshots under singleton lease with zero external side effects."""
        if isinstance(observations, (str, bytes)) or not isinstance(observations, Sequence):
            raise StoreValidationError("observations must be a sequence of ObservedPrSnapshot")
        now = _req_num("now", self._store._clock())
        prepared: list[tuple[ObservedPrSnapshot, str, dict[str, Any], dict[str, Any]]] = []
        seen_prs: set[tuple[str, int]] = set()
        for item in observations:
            if not isinstance(item, ObservedPrSnapshot):
                raise StoreValidationError("each observation must be an ObservedPrSnapshot")
            if item.observed_at > now:
                raise StoreValidationError("observed_at cannot be in the future relative to store clock")
            pr_id = (item.repo, item.pr_number)
            if pr_id in seen_prs:
                raise StoreValidationError(f"duplicate observation for {item.repo}#{item.pr_number}")
            seen_prs.add(pr_id)
            intent_payload, payload = item.to_intent_payload(), item.to_metadata()
            _serialize_metadata(payload)
            _serialize_metadata({**payload, "retired": True, "retired_outcome": "cancelled", "retired_at": sys.float_info.max})
            _serialize_metadata(intent_payload)
            prepared.append((item, item.work_key, payload, intent_payload))
        lease = self._acquire_or_renew_lease()
        if lease is None:
            return ShadowTickResult(
                lease_key=self._lease_key, owner_id=self._owner_id, status="standby_lease_held_by_other",
                lease_acquired=False, fencing_token=None, observed_at=_req_num("now", self._store._clock()),
                items_recorded=0, items_unchanged=0, intents_recorded=0, intents_reconciled=0,
            )
        recorded = unchanged = intents_created = reconciled = 0
        try:
            for intent in self._store.list_uncertain_intents(lease_key=lease.lease_key):
                if intent.action_type == "shadow_observe":
                    reconciled += int(self._reconcile_uncertain_intent(lease, intent, settle_unmatched=False))
            for snap, work_key, payload, intent_payload in prepared:
                did_record, did_create, did_reconcile = self._apply_observation_atomic(lease, snap, work_key, payload, intent_payload)
                recorded += int(did_record)
                unchanged += int(not did_record)
                intents_created += int(did_create)
                reconciled += int(did_reconcile)
            for intent in self._store.list_uncertain_intents(lease_key=lease.lease_key):
                if intent.action_type == "shadow_observe":
                    reconciled += int(self._reconcile_uncertain_intent(lease, intent, settle_unmatched=True))
        except StaleFencingTokenError:
            self._lease = None
            raise
        return ShadowTickResult(
            lease_key=self._lease_key, owner_id=self._owner_id, status="observed", lease_acquired=True,
            fencing_token=lease.fencing_token, observed_at=lease.acquired_at,
            items_recorded=recorded, items_unchanged=unchanged, intents_recorded=intents_created,
            intents_reconciled=reconciled,
        )


def build_operator_lifecycle_view(
    store: OperatorStore, *, lease_key: str, stale_after_seconds: float = 300.0,
    installed_version: str | None = None, serving_version: str | None = None,
) -> dict[str, Any]:
    """Build deterministic private metadata-only Board/Operator lifecycle projection."""
    if not isinstance(store, OperatorStore):
        raise StoreValidationError("store must be an OperatorStore")
    lkey = _req_str("lease_key", lease_key)
    stale_after = _req_num("stale_after_seconds", stale_after_seconds, positive=True)
    installed = __version__ if installed_version is None else _req_str("installed_version", installed_version)
    serving = __version__ if serving_version is None else _req_str("serving_version", serving_version)
    with _read_tx(store) as conn:
        now = _req_num("now", store._clock())
        projection = _build_projection_in_tx(conn, now, lkey)
        rows = conn.execute("SELECT work_key, state, payload_metadata_json, fencing_token, updated_at FROM work_items WHERE lease_key=? ORDER BY work_key ASC", (lkey,)).fetchall()
    leases = projection["leases"]
    if not leases or leases[0]["owner_id"] is None:
        lease_state = "unleased"
        lease_info: dict[str, Any] = {"lease_key": _redact_str(lkey), "owner_id": None, "fencing_token": None, "lease_state": lease_state, "acquired_at": None, "renew_by": None, "expires_at": None, "clock_skew": False}
    else:
        entry, raw_status = leases[0], str(leases[0]["status"])
        lease_state = _LEASE_STATUS_MAP.get(raw_status)
        if lease_state is None:
            raise StoreSchemaError(f"unexpected lease status in projection: {raw_status!r}")
        lease_info = {"lease_key": entry["lease_key"], "owner_id": entry["owner_id"], "fencing_token": entry["fencing_token"], "lease_state": lease_state, "acquired_at": entry["acquired_at"], "renew_by": entry["renew_by"], "expires_at": entry["expires_at"], "clock_skew": raw_status == "clock_skew"}
    counts, active_items, retired_count, last_observed_at = {state: 0 for state in GATE_STATES}, [], 0, None
    for row in rows:
        meta = _decode_redacted_json(row["payload_metadata_json"], "payload_metadata_json") or {}
        state = str(row["state"])
        if state in TERMINAL_WORK_STATES:
            retired_count += 1
            if meta.get("schema") == SHADOW_OBSERVATION_SCHEMA and "observed_at" in meta:
                obs_at = _finite_float("observed_at", meta["observed_at"])
                if obs_at < 0.0:
                    raise StoreSchemaError("negative observed_at timestamp in operator store")
                last_observed_at = obs_at if (last_observed_at is None or obs_at > last_observed_at) else last_observed_at
            continue
        if state not in _GATE_STATE_SET:
            if meta.get("schema") == SHADOW_OBSERVATION_SCHEMA:
                raise StoreSchemaError(f"unexpected shadow gate_state in store: {state!r}")
            continue
        updated_at = _finite_float("updated_at", row["updated_at"])
        item_obs_at = _finite_float("observed_at", meta["observed_at"]) if "observed_at" in meta else updated_at
        if item_obs_at < 0.0:
            raise StoreSchemaError("negative observed_at timestamp in operator store")
        last_observed_at = item_obs_at if (last_observed_at is None or item_obs_at > last_observed_at) else last_observed_at
        counts[state] += 1
        pending, blocked, pr_num = meta.get("pending_lanes"), meta.get("blocked_lanes"), meta.get("pr_number")
        active_items.append({
            "work_key": _redact_str(str(row["work_key"])), "repo": _redact_str(str(meta.get("repo", ""))),
            "pr_number": pr_num if isinstance(pr_num, int) and not isinstance(pr_num, bool) else None,
            "head_sha": _redact_str(str(meta.get("head_sha", ""))), "gate_state": state,
            "action_needed": _redact_str(str(meta.get("action_needed", "none"))),
            "pending_lanes": [_redact_str(str(x)) for x in pending] if isinstance(pending, list) else [],
            "blocked_lanes": [_redact_str(str(x)) for x in blocked] if isinstance(blocked, list) else [],
            "observed_at": item_obs_at, "fencing_token": int(row["fencing_token"]), "updated_at": updated_at,
        })
    active_items.sort(key=lambda item: (_GATE_PRIORITY[item["gate_state"]], item["work_key"]))
    if last_observed_at is None:
        age_seconds, freshness_state, freshness_skew = None, "no_observations", False
    else:
        age_seconds = now - last_observed_at
        if not math.isfinite(age_seconds):
            raise StoreSchemaError("computed freshness age_seconds is non-finite")
        freshness_skew = age_seconds < 0.0
        freshness_state = "stale" if (freshness_skew or age_seconds > stale_after) else "fresh"
    uncertain_intents = int(projection["action_intents"]["uncertain"])
    return {
        "schema": LIFECYCLE_VIEW_SCHEMA, "schema_version": projection["schema_version"], "observed_at": now,
        "lease_key": _redact_str(lkey), "observe_only": True,
        "installed_version": _redact_str(installed), "serving_version": _redact_str(serving), "version_drift": installed != serving,
        "privacy_boundary": {"loopback_default": True, "metadata_only": True, "source_uploaded": False},
        "lease": lease_info,
        "freshness": {"last_observed_at": last_observed_at, "age_seconds": age_seconds, "stale_after_seconds": stale_after, "freshness_state": freshness_state, "clock_skew": freshness_skew},
        "queue": {"counts": counts, "total_active": len(active_items), "retired_count": retired_count, "active_items": active_items, "uncertain_intent_count": uncertain_intents, "recovery_needed": uncertain_intents > 0 or lease_state in ("renewal_gap", "expired")},
        "store_totals": dict(projection["totals"]),
    }
